import json
from threading import Thread
from http.server import HTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import pytest
from app.monitor_config import save_config, read_config, validate
from app.web.server import Handler
from app.config import load_settings
from app.products.target_filter import rejection_reason


def test_idle_connection_does_not_block_dashboard():
    import socket
    from threading import Event

    accepted = Event()

    class ShortTimeoutHandler(Handler):
        timeout = 0.1

        def setup(self):
            super().setup()
            accepted.set()

    server = HTTPServer(('127.0.0.1', 0), ShortTimeoutHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(server.server_address, timeout=1):
            assert accepted.wait(1)
            with urlopen(f'http://127.0.0.1:{server.server_port}/', timeout=1) as response:
                assert response.status == 200
                assert '商品與價格' in response.read().decode()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_saved_settings_drive_groups_and_matching(tmp_path, monkeypatch):
    monkeypatch.setenv('MONITOR_CONFIG_PATH', str(tmp_path / 'settings.json'))
    save_config({'groups': [{'url': 'https://www.facebook.com/groups/123/?foo=bar'}],
                 'products': [{'keyword': 'Nintendo Switch', 'max_price': 6000}]})
    assert read_config()['groups'][0]['url'] == 'https://www.facebook.com/groups/123/'
    assert load_settings(tmp_path / '.env').facebook_group_urls == ('https://www.facebook.com/groups/123/',)
    assert rejection_reason('Nintendo Switch', 5500, None) is None
    assert rejection_reason('Nintendo Switch', 6001, None) == 'custom_product_or_price'
    assert rejection_reason('Nintendo Switch', None, None) is not None
    assert rejection_reason('Other product', 1000, None) is not None


@pytest.mark.parametrize('url', ['https://evil.com/groups/123', 'https://www.facebook.com.evil.com/groups/123', 'https://www.facebook.com/groups/', 'javascript:alert(1)'])
def test_reject_invalid_group(url):
    with pytest.raises(ValueError):
        validate({'groups': [{'url': url}], 'products': [{'keyword': 'test', 'max_price': 100}]})


def test_http_save_reload_and_cross_origin(tmp_path, monkeypatch):
    monkeypatch.setenv('MONITOR_CONFIG_PATH', str(tmp_path / 'settings.json'))
    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    payload = json.dumps({'groups': [{'name': 'Test', 'url': 'https://www.facebook.com/groups/123'}], 'products': [{'keyword': '相機', 'max_price': 5000}]}).encode()
    try:
        assert '商品與價格' in urlopen(base).read().decode()
        request = Request(base + '/api/settings', payload, {'Content-Type': 'application/json'})
        with urlopen(request) as response:
            assert response.status == 200
        assert json.load(urlopen(base + '/api/settings'))['products'][0]['keyword'] == '相機'
        request.add_header('Origin', 'https://evil.example')
        with pytest.raises(HTTPError) as error:
            urlopen(request)
        assert error.value.code == 403
        bad = Request(base + '/api/settings', b'{}', {'Content-Type': 'application/json'})
        with pytest.raises(HTTPError) as error:
            urlopen(bad)
        assert error.value.code == 400
        assert read_config()['products'][0]['max_price'] == 5000
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_marketplace_query_validation_and_backward_compatibility(tmp_path, monkeypatch):
    from app.monitor_config import marketplace_query
    monkeypatch.setenv('MONITOR_CONFIG_PATH', str(tmp_path/'settings.json'))
    value = {'groups': [{'url': 'https://www.facebook.com/groups/123/'}],
             'products': [{'keyword': '相機', 'max_price': 10000}]}
    assert marketplace_query() == 'iPhone 17 Pro Max'
    assert validate(value)['marketplace_query'] == 'iPhone 17 Pro Max'
    save_config({**value, 'marketplace_query': ' Sony A7 '})
    assert marketplace_query() == 'Sony A7'
    for query in ('', '   ', None, 123, 'x'*121):
        with pytest.raises(ValueError):
            validate({**value, 'marketplace_query': query})


def test_query_only_change_preserves_default_filters(tmp_path, monkeypatch):
    monkeypatch.setenv('MONITOR_CONFIG_PATH', str(tmp_path/'settings.json'))
    save_config({'groups': [{'url': 'https://www.facebook.com/groups/123/'}],
                 'products': [], 'marketplace_query': 'iPhone 17'})
    assert rejection_reason('iPhone 17 Pro Max 256GB', 30000, '新竹市') is None
    assert rejection_reason('iPhone 17 Pro Max 256GB', 30000, '臺北市') == 'location'
    assert rejection_reason('Sony A7', 1000, '新竹市') == 'model'


def test_web_pause_and_resume_control(tmp_path, monkeypatch):
    monkeypatch.setenv('MONITOR_STATUS_PATH', str(tmp_path / 'monitor-status.json'))
    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        assert 'toggle-pause' in urlopen(base).read().decode()
        assert json.load(urlopen(base + '/api/status'))['paused'] is False

        pause_req = Request(base + '/api/control', json.dumps({'action': 'pause'}).encode(),
                            {'Content-Type': 'application/json'})
        with urlopen(pause_req) as response:
            assert response.status == 200
            assert json.load(response)['paused'] is True
        assert (tmp_path / 'fast_monitor.pause').exists()
        assert json.load(urlopen(base + '/api/status'))['paused'] is True

        resume_req = Request(base + '/api/control', json.dumps({'action': 'resume'}).encode(),
                             {'Content-Type': 'application/json'})
        with urlopen(resume_req) as response:
            assert response.status == 200
            assert json.load(response)['paused'] is False
        assert not (tmp_path / 'fast_monitor.pause').exists()
        assert json.load(urlopen(base + '/api/status'))['paused'] is False

        bad_req = Request(base + '/api/control', json.dumps({'action': 'invalid'}).encode(),
                          {'Content-Type': 'application/json'})
        with pytest.raises(HTTPError) as error:
            urlopen(bad_req)
        assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
