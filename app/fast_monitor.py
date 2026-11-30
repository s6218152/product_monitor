"""Fair incremental scheduling. All browser work shares one persistent context."""
import random
from collections import deque
from dataclasses import dataclass
from dataclasses import asdict
import hashlib
import json
from html import escape
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import logging
import time
from urllib.parse import quote_plus, urlsplit

from app.collectors.groups.playwright_client import snapshot, post_from_article, structured_posts, has_usable_posts
from app.collectors.marketplace.playwright_client import PlaywrightMarketplaceCollector, _matches_query
from app.notifications.telegram import TelegramError, format_listings, send_html
from app.products.normalizer import normalize_group, normalize_marketplace

LOGGER = logging.getLogger(__name__)
TAIPEI = ZoneInfo('Asia/Taipei')


def is_night_time() -> bool:
    """Check if current time is night time in Taiwan (01:30 - 07:30)."""
    now = datetime.now(TAIPEI)
    minutes = now.hour * 60 + now.minute
    return (1 * 60 + 30) <= minutes < (7 * 60 + 30)


class FacebookLoginRequired(RuntimeError):
    """One shared browser session requires the owner's interactive login."""


class BrowserRecoveryNeeded(RuntimeError):
    """The browser context cannot create a usable replacement page."""


@dataclass
class Job:
    name: str
    interval: float
    due: float = 0
    last_finished: float | None = None


class Scheduler:
    def __init__(self, group_urls, *, marketplace_interval=120, group_interval=300):
        self.default_groups = tuple(group_urls)
        self.group_interval = group_interval
        self.jobs = [Job('marketplace', marketplace_interval)]
        self.jobs.extend(Job(url, group_interval) for url in self.default_groups)
        self.jobs.extend([Job('details', 1), Job('notifications', 30), Job('catchup', 900)])

    def sync_groups(self, urls):
        """Keep retained jobs' timing; newly added groups are ready immediately."""
        internal = {'marketplace', 'details', 'notifications', 'catchup'}
        urls = tuple(dict.fromkeys(urls))
        current = tuple(job.name for job in self.jobs if job.name not in internal)
        if current == urls:
            return False
        existing = {job.name: job for job in self.jobs}
        self.jobs = [existing['marketplace']]
        self.jobs.extend(existing.get(url) or Job(url, self.group_interval) for url in urls)
        self.jobs.extend(existing[name] for name in ('details', 'notifications', 'catchup'))
        return True

    def next(self, now):
        ready = [job for job in self.jobs if job.due <= now]
        # Periodic notifications must not wait behind the entire startup group backlog.
        notifications = next((job for job in ready if job.name == 'notifications' and now - job.due >= 15), None)
        return notifications or (min(ready, key=lambda job: job.due) if ready else None)

    def finish(self, job, started, finished, *, jitter=True):
        # Schedule from scan start, not completion; slow jobs cannot silently
        # add their duration to every requested interval.
        job.last_finished = finished
        base_interval = job.interval
        if jitter and job.name not in ('details', 'notifications') and is_night_time():
            base_interval *= 3.0  # Slow down scans by 3x during late night (01:30 - 07:30)
        # Apply +/- 20% random jitter for browser scans to prevent fixed robotic periodicity
        if jitter and job.name not in ('details', 'notifications') and base_interval > 10:
            actual_interval = base_interval * random.uniform(0.85, 1.25)
        else:
            actual_interval = base_interval
        job.due = max(started + actual_interval, finished)


class FastMonitor:
    def __init__(self, context, repository, settings):
        self.context, self.repository, self.settings = context, repository, settings
        self.attach_context(context)
        self.detail_queue = deque()
        self.queued = set()
        self.detail_retry = {}
        self.detail_attempts = {}
        self.discovery_times = {}
        self.group_plain = set()
        self.alert_times = {}
        self.zero_scans = {}
        self.catchup_scrolls = 6
        self.rate_limited = False
        self.rate_limit_until = 0

    def attach_context(self, context):
        self.context = context
        self.page_faults = set()
        for name in ('search_page', 'group_page', 'detail_page'):
            self.new_page(name)

    def new_page(self, name):
        try:
            page = self.context.new_page()
            page.on('crash', lambda _: self.page_faults.add(name))
            page.on('close', lambda _: self.page_faults.add(name))
            setattr(self, name, page)
            self.page_faults.discard(name)
        except Exception as error:
            raise BrowserRecoveryNeeded(f'Cannot replace {name}') from error

    def recover_page(self, name):
        old = getattr(self, name)
        try:
            old.close()
        except Exception:
            pass
        self.new_page(name)
        LOGGER.warning('page_recovered page=%s queue=%d', name, len(self.detail_queue))

    @staticmethod
    def fingerprint(item):
        from app.products.text import normalize_text
        return hashlib.sha256(f'{normalize_text(item.title)}|{item.price}'.encode()).hexdigest()

    def retry_detail(self, item, reason):
        old = self.repository.get_detail_task(item.source_id)
        missing_fields = reason.startswith('missing_') and reason != 'missing_item_data'
        same_kind = old and (old['reason'] == reason or
            (not missing_fields and old['state'] in ('transient_retry', 'cooldown')))
        attempts = old['attempts'] + 1 if same_kind else 1
        discovered_dt = (
            datetime.fromisoformat(old['discovered_at']) if old and old['discovered_at']
            else self.discovery_times.get(item.source_id, datetime.now(timezone.utc))
        )
        age_seconds = (datetime.now(timezone.utc) - discovered_dt).total_seconds()
        if reason == 'listing_unavailable' and attempts >= 2:
            state, delay = 'abandoned', 86400 * 365
        elif reason == 'listing_unavailable':
            state, delay = 'unavailable', 21600
        elif missing_fields and attempts >= 3:
            state, delay = 'abandoned', 86400 * 365
        elif missing_fields and attempts >= 2:
            state, delay = 'awaiting_data', 21600
        elif missing_fields:
            state, delay = 'confirm_missing', 30
        elif attempts >= 5 or age_seconds > 86400:
            state, delay = 'abandoned', 86400 * 365
        elif attempts >= 3:
            state, delay = 'cooldown', 900
        else:
            state, delay = 'transient_retry', 30 * attempts
        payload = asdict(item)
        if payload['created_at']:
            payload['created_at'] = payload['created_at'].isoformat()
        discovered = discovered_dt.isoformat()
        self.repository.defer_detail(source_id=item.source_id, payload=json.dumps(payload), fingerprint=self.fingerprint(item),
            state=state, reason=reason, attempts=attempts, delay_seconds=delay, discovered_at=discovered)
        self.queued.discard(item.source_id)
        self.discovery_times.pop(item.source_id, None)
        LOGGER.warning('detail_deferred id=%s reason=%s state=%s attempts=%d delay=%ds', item.source_id, reason, state, attempts, delay)

    @staticmethod
    def check_login(page):
        context = getattr(page, 'context', None)
        missing_cookie = context is not None and not any(cookie['name'] == 'c_user' for cookie in context.cookies('https://www.facebook.com'))
        if missing_cookie or 'login' in page.url or page.locator('input[name="email"]').count():
            raise FacebookLoginRequired('Facebook 登入已失效，請在 VM 專用瀏覽器重新登入')

    def enqueue(self, item, *, refresh=False):
        if item.source_id in self.queued:
            return
        from app.monitor_config import read_config
        config = read_config()
        # Early-filter: skip opening expensive detail page if card price already exceeds all configured products
        if config and config.get('products') and item.price is not None and item.price > 0:
            matching_max_prices = [
                p['max_price'] for p in config['products']
                if p.get('source', 'both') in ('both', 'marketplace')
            ]
            if matching_max_prices and item.price > max(matching_max_prices):
                LOGGER.info('card_price_exceeds_max id=%s price=%s max=%s skip_detail=true',
                            item.source_id, item.price, max(matching_max_prices))
                return
        task = self.repository.get_detail_task(item.source_id)
        changed = task and task['fingerprint'] != self.fingerprint(item)
        if task and not changed:
            return  # Delayed tasks are restored by details(), not every search.
        if changed:
            self.discovery_times[item.source_id] = datetime.fromisoformat(task['discovered_at'])
            self.repository.clear_detail_task(item.source_id)
            LOGGER.info('detail_recheck_on_card_change id=%s', item.source_id)
        row = self.repository.get('marketplace', item.source_id)
        if row and not refresh and not changed:
            return
        if row:
            observed = datetime.fromisoformat(row['observed_at']) if row['observed_at'] else None
            if not changed and observed and (datetime.now(timezone.utc)-observed).total_seconds() < 900:
                return
            self.detail_queue.append(item)
        else:
            self.detail_queue.appendleft(item)
            self.discovery_times.setdefault(item.source_id, datetime.now(timezone.utc))
        self.queued.add(item.source_id)

    def marketplace(self, *, catchup=False):
        page = self.search_page
        from app.monitor_config import marketplace_query
        search_term = marketplace_query()
        reporter = getattr(self, 'status_reporter', None)
        if reporter:
            reporter.data['marketplace_query'] = search_term
            reporter.write()
        from app.monitor_config import read_config
        config = read_config()
        if config and not config['marketplace_enabled']:
            return
        query = quote_plus(search_term)
        page.goto(f'https://www.facebook.com/marketplace/search/?query={query}&sortBy=creation_time_descend',
                  wait_until='domcontentloaded', timeout=15000)
        self.check_login(page)
        page.wait_for_timeout(1500)
        # URL parameters alone are not proof that Facebook applied the sort.
        labels = page.locator('[role="combobox"], [aria-haspopup="listbox"]').all_text_contents()
        confirmed = any(
            ('Date listed' in label or '刊登日期' in label or '上架日期' in label)
            and ('Newest' in label or '最新' in label or '由新到舊' in label)
            for label in labels
        )
        LOGGER.info('marketplace_sort requested=newest confirmed=%s', confirmed)
        if not confirmed:
            LOGGER.warning('marketplace_sort_unconfirmed coverage_not_guaranteed')
        found = {}
        deadline = time.monotonic() + (25 if catchup else 8)
        for _ in range((self.catchup_scrolls if catchup else 2) + 1):
            PlaywrightMarketplaceCollector._collect_cards(page, found)
            if time.monotonic() >= deadline:
                break
            page.mouse.wheel(0, random.randint(1500, 2200))
            page.wait_for_timeout(random.randint(600, 1100))
        for item in reversed(list(found.values())):
            if _matches_query(item, search_term):
                self.enqueue(item)
        if catchup:
            # Refresh known items after discovery work. A burst of new items
            # must not be queued behind every previously seen listing.
            for item in found.values():
                if _matches_query(item, search_term):
                    self.enqueue(item, refresh=True)
            self.catchup_scrolls = 6 if self.catchup_scrolls >= 10 else self.catchup_scrolls + 2
        LOGGER.info('scan source=marketplace mode=%s cards=%d queue=%d', 'catchup' if catchup else 'fast', len(found), len(self.detail_queue))

    def details(self):
        from app.monitor_config import read_config
        config = read_config()
        if config and not config['marketplace_enabled']:
            return
        from dataclasses import replace
        if not self.detail_queue:
            from app.collectors.marketplace.models import RawMarketplaceListing
            for task in self.repository.due_detail_tasks(5):
                if task['source_id'] in self.queued:
                    continue
                values = json.loads(task['payload'])
                if values.get('created_at'):
                    values['created_at'] = datetime.fromisoformat(values['created_at'])
                self.detail_queue.append(RawMarketplaceListing(**values))
                self.queued.add(task['source_id'])
                self.discovery_times[task['source_id']] = datetime.fromisoformat(task['discovered_at'])
        if not self.detail_queue:
            return
        item = self.detail_queue.popleft()
        self.queued.remove(item.source_id)
        try:
            page = self.detail_page
            page.goto(item.url, wait_until='domcontentloaded', timeout=12000)
            self.check_login(page)
            page.wait_for_timeout(700)
            # Reuse the source-isolated HTML parser without another navigation.
            from app.collectors.marketplace.playwright_client import _listing_data, _creation_time, _location, _text_field
            data = _listing_data(page.content(), item.source_id)
            description = _text_field(data, 'redacted_description')
            if not data:
                unavailable = hasattr(page, 'get_by_text') and any(page.get_by_text(text, exact=True).count() for text in
                    ('此商品已不再提供', '此商品已售出', 'This listing is no longer available', 'This listing has been sold'))
                self.retry_detail(item, 'listing_unavailable' if unavailable else 'missing_item_data')
                return
            # Card prices may be stale; prefer the detail parser's description
            # only when it includes an unambiguous sale price.
            from app.products.price_parser import parse_price
            enriched = replace(item, description=description or item.description,
                               location=_location(data) or item.location,
                               created_at=_creation_time(data), price=parse_price(description or '') or item.price)
            listing = normalize_marketplace(enriched)
            from app.products.matcher import KeywordMatcher
            from app.products.storage_parser import parse_storage_gb
            content = f'{listing.title} {listing.description or ""}'
            missing = []
            if parse_storage_gb(content) is None:
                missing.append('capacity')
            if listing.price is None or listing.price <= 0:
                missing.append('price')
            if not listing.location:
                missing.append('location')
            LOGGER.info('detail_fields id=%s description_present=%s missing=%s post_time_known=%s',
                        item.source_id, bool(description), ','.join(missing) or 'none', listing.created_at is not None)
            if missing and KeywordMatcher(('iPhone 17 Pro Max',)).matches(content):
                # Do not overwrite a previously validated record with an
                # incomplete refresh, or notify with missing required fields.
                self.retry_detail(item, 'missing_' + '_'.join(missing))
                return
            if item.source_id in self.discovery_times:
                listing = replace(listing, first_seen_at=self.discovery_times.pop(item.source_id))
            self.save(listing)
            self.repository.clear_detail_task(item.source_id)
            self.detail_retry.pop(item.source_id, None)
            self.detail_attempts.pop(item.source_id, None)
        except Exception as error:
            self.retry_detail(item, type(error).__name__)
            raise

    def group(self, url):
        page = self.group_page
        plain = url in self.group_plain
        target = url if plain else url.rstrip('/') + '/?sorting_setting=CHRONOLOGICAL'
        page.goto(target, wait_until='domcontentloaded', timeout=12000)
        self.check_login(page)
        deadline = time.monotonic() + 8
        seen = set()
        for step in range(3):
            page.wait_for_timeout(random.randint(800, 1300))
            if step == 0:
                from app.group_names import capture_name
                capture_name(page, url)
            for label in ('查看更多', '顯示更多'):
                controls = page.get_by_text(label, exact=True)
                for index in range(min(controls.count(), 3)):
                    if time.monotonic() >= deadline:
                        break
                    try:
                        controls.nth(index).click(timeout=200)
                    except Exception:
                        pass
            records = snapshot(page)
            if not has_usable_posts(records):
                records = structured_posts(page, url)
                LOGGER.info('group_structured_fallback url=%s records=%d', url, len(records))
            for record in records:
                post = post_from_article(record['text'], record['href'], timestamp=record['timestamp'],
                    time_label=record['timeLabel'], group_id=urlsplit(url).path.strip('/').split('/')[1])
                if post and post.source_id not in seen:
                    seen.add(post.source_id)
                    self.save(normalize_group(post))
            if time.monotonic() >= deadline:
                break
            page.mouse.wheel(0, random.randint(1500, 2200))
        if not seen:
            self.zero_scans[url] = self.zero_scans.get(url, 0) + 1
            if self.zero_scans[url] >= 3:
                self.alert('zero:' + url, '群組連續三次未解析到貼文：' + url)
            if plain:
                self.group_plain.discard(url)
            else:
                self.group_plain.add(url)
            LOGGER.warning('group_zero_posts url=%s next_scan_alternate_mode=true', url)
        else:
            self.zero_scans[url] = 0
        LOGGER.info('scan source=group url=%s posts=%d sort=%s', url, len(seen), 'plain_unconfirmed' if plain else 'chronological_requested')
        return len(seen)

    def save(self, listing):
        result = self.repository.save(listing)
        LOGGER.info('listing source=%s id=%s new=%s rejection=%s', listing.source, listing.source_id, result.is_new, result.rejection_reason)
        if result.is_eligible:
            self.notifications(limit=1, listing_id=self.repository.get(listing.source, listing.source_id)['id'])

    def alert(self, key, message):
        now = time.monotonic()
        if now - self.alert_times.get(key, -100000) < 1800:
            return
        self.alert_times[key] = now
        LOGGER.warning('monitor_alert key=%s', key)
        try:
            send_html(self.settings.telegram_bot_token or '', self.settings.telegram_chat_id or '',
                      '⚠️ 監控異常\n' + escape(message), timeout=5)
        except Exception:
            LOGGER.warning('monitor_alert_delivery_failed key=%s', key)

    def notifications(self, *, limit=1, listing_id=None):
        from app.monitor_config import read_config
        config = read_config()
        excluded = ('marketplace',) if config and not config['marketplace_enabled'] else ()
        rows = self.repository.list_recent(None if listing_id else limit, only_unnotified=True, only_eligible=True, exclude_sources=excluded)
        if listing_id is not None:
            rows = [row for row in rows if row['id'] == listing_id]
        for row in rows:
            row = self.repository.refresh_assessment(row['id'])
            if row is None or not row['eligible']:
                continue
            now = datetime.now(timezone.utc)
            posted = datetime.fromisoformat(row['last_seen_at']) if row['last_seen_at'] else None
            # Check if this is a price drop notification for an already-notified item
            is_price_drop = (
                row['notified_at'] is not None
                and row['notified_price'] is not None
                and row['price'] is not None
                and row['price'] < row['notified_price']
            )
            # For first-time notifications (not a price drop), skip stale listings posted > 24 hours ago (86400s)
            if not is_price_drop and posted and (now - posted).total_seconds() > 86400:
                LOGGER.info('skip_stale_notification id=%s age_seconds=%.1f title=%s',
                            row['id'], (now - posted).total_seconds(), row['title'])
                self.repository.mark_notified(row['id'], sent_price=row['price'])
                continue
            try:
                send_html(self.settings.telegram_bot_token or '', self.settings.telegram_chat_id or '', format_listings([row]), timeout=10)
                if getattr(self, 'rate_limited', False):
                    self.rate_limited = False
                    self.alert('rate_limit_recovered', '✅ Telegram 限流已解除，恢復正常發送推播通知。')
            except Exception as error:
                delay = getattr(error, 'retry_after', None) or 60
                self.repository.mark_notification_failed(row['id'], str(error), retry_after_seconds=delay)
                if isinstance(error, TelegramError) and error.status_code == 429:
                    self.repository.defer_notifications(delay)
                    self.rate_limited = True
                    self.rate_limit_until = time.monotonic() + delay
                    self.alert('rate_limited', f'⚠️ Telegram 觸發發送限流 (429)！\n已自動暫停發送，預計延後 {delay} 秒後重試。')
                raise
            self.repository.mark_notified(row['id'], sent_price=row['price'])
            now = datetime.now(timezone.utc)
            posted = datetime.fromisoformat(row['last_seen_at']) if row['last_seen_at'] else None
            latency = (now - posted).total_seconds() if posted else None
            discovery_delay = (now-datetime.fromisoformat(row['first_seen_at'])).total_seconds()
            LOGGER.info('notification_sent id=%s publication_delay_seconds=%s discovery_to_send_seconds=%.1f within_10min=%s', row['id'], latency, discovery_delay, latency <= 600 if latency is not None else 'unknown')

    def run(self, scheduler, *, clock=time.monotonic, sleep=time.sleep, duration=14400, should_stop=lambda: False):
        end = clock() + duration
        failures = {}
        reporter = getattr(self, 'status_reporter', None)
        config = None
        auth_retry_at = 0
        auth_required = False
        auth_alerted = False
        next_config_check = 0
        while clock() < end and not should_stop():
            if clock() >= next_config_check:
                next_config_check = clock() + 2
                try:
                    from app.monitor_config import read_config
                    config = read_config()
                    urls = tuple(group['url'] for group in config['groups']) if config else scheduler.default_groups
                    if scheduler.sync_groups(urls):
                        active = set(urls)
                        if hasattr(self, 'group_plain'):
                            self.group_plain.intersection_update(active)
                        if hasattr(self, 'zero_scans'):
                            self.zero_scans = {url: count for url, count in self.zero_scans.items() if url in active}
                        failures = {name: count for name, count in failures.items()
                                    if name in {job.name for job in scheduler.jobs}}
                        if reporter:
                            reporter.groups_applied(urls, scheduler)
                        LOGGER.info('group_config_applied groups=%d', len(urls))
                except (OSError, ValueError):
                    LOGGER.warning('group_config_reload_failed keeping_previous_groups=true', exc_info=True)
            if reporter:
                reporter.pulse()
            now = clock()
            if getattr(self, 'rate_limited', False) and now >= getattr(self, 'rate_limit_until', 0):
                self.rate_limited = False
                self.alert('rate_limit_recovered', '✅ Telegram 限流冷卻期已過，恢復正常推播通知。')
            disabled = config is not None and not config['marketplace_enabled']
            if disabled:
                for scheduled in scheduler.jobs:
                    if scheduled.name in ('marketplace', 'catchup', 'details'):
                        scheduled.due = max(scheduled.due, now + .5)
            if reporter:
                reporter.data['marketplace_enabled'] = not disabled
            if auth_required and now < auth_retry_at:
                for scheduled in scheduler.jobs:
                    if scheduled.name != 'notifications':
                        scheduled.due = max(scheduled.due, auth_retry_at)
            job = scheduler.next(now)
            if job is None:
                sleep(0.5)
                continue
            started = clock()
            retry_soon = False
            outcome = 'success'
            error_type = None
            if reporter:
                reporter.begin(job.name)
            overdue = max(0, started - job.due) if job.due else 0
            if overdue > 60:
                LOGGER.warning('scan_overdue source=%s seconds=%.1f', job.name, overdue)
            if overdue > 120:
                self.alert('overdue:' + job.name, f'掃描落後預定時間 {overdue:.0f} 秒：{job.name}')
            try:
                page_name = ('search_page' if job.name in ('marketplace', 'catchup') else
                             'detail_page' if job.name == 'details' else
                             'group_page' if job.name != 'notifications' else None)
                if page_name and page_name in getattr(self, 'page_faults', set()):
                    self.recover_page(page_name)
                if job.name in ('marketplace', 'catchup'):
                    self.marketplace(catchup=job.name == 'catchup')
                elif job.name == 'details':
                    self.details()
                elif job.name == 'notifications':
                    self.notifications()
                else:
                    count = self.group(job.name)
                    if count == 0:
                        outcome = 'empty'
                if job.name != 'notifications' and auth_required:
                    auth_required = False
                    auth_alerted = False
                    if reporter:
                        reporter.data.update(facebook_auth_required=False, state='running', message='Facebook 登入已恢復')
                failures[job.name] = 0
            except Exception as error:
                outcome = 'failed'
                error_type = type(error).__name__
                if isinstance(error, BrowserRecoveryNeeded):
                    raise
                failures[job.name] = failures.get(job.name, 0) + 1
                LOGGER.warning('scan_failed source=%s error_type=%s error=%s', job.name, type(error).__name__, str(error)[:500])
                if isinstance(error, FacebookLoginRequired):
                    outcome = 'auth_required'
                    auth_required = True
                    auth_retry_at = clock() + 300
                    if reporter:
                        reporter.data.update(facebook_auth_required=True, state='auth_required', message=str(error))
                        for name, scan in reporter.data['scans'].items():
                            if name != 'notifications':
                                scan.update(outcome='auth_required', error='FacebookLoginRequired')
                    if not auth_alerted:
                        self.alert('facebook_login_required', 'Facebook 登入已失效，所有群組暫停掃描。請在 VM 專用瀏覽器重新登入；每 5 分鐘確認一次，不再逐群組重複告警。')
                        auth_alerted = True
                    continue
                message = str(error)
                closed = type(error).__name__ == 'TargetClosedError' or 'Page crashed' in message or 'Target crashed' in message
                if page_name and (closed or (type(error).__name__ == 'TimeoutError' and failures[job.name] >= 2)):
                    self.recover_page(page_name)
                    # Attempt again soon instead of waiting the full scan interval.
                    retry_soon = True
                if closed:
                    LOGGER.warning('scan_recovery_requested source=%s', job.name)
                elif failures[job.name] >= 3:
                    self.alert('failed:' + job.name, f'{job.name} 連續執行失敗：{type(error).__name__}，請檢查日誌')
            finally:
                if reporter:
                    reporter.finish(job.name, outcome, clock()-started, error_type)
                scheduler.finish(job, started, clock())
                if retry_soon:
                    job.due = min(job.due, clock() + 15)
                LOGGER.info('scan_completed source=%s elapsed=%.1f queue=%d outcome=%s', job.name, clock()-started, len(self.detail_queue), outcome)
