"""Loopback-only settings server; no third-party dependencies."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import argparse
import json
import os
from pathlib import Path
from app.config import load_settings
from app.monitor_config import read_config, save_config


class Handler(BaseHTTPRequestHandler):
    # Browsers may open an idle connection before sending a request. Bound the
    # wait so one abandoned connection cannot block this single-threaded server.
    timeout = 5

    def respond(self, status, value, content_type='application/json; charset=utf-8'):
        body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/':
            return self.respond(200, Path(__file__).with_name('index.html').read_bytes(), 'text/html; charset=utf-8')
        if self.path == '/api/status':
            from app.monitor_status import read_status
            return self.respond(200, read_status())
        if self.path == '/api/settings':
            try:
                settings = load_settings()
                value = read_config() or {'groups': [{'name': '', 'url': url} for url in settings.facebook_group_urls], 'products': [], 'marketplace_query': 'iPhone 17 Pro Max', 'marketplace_enabled': True}
                from app.group_names import read_names, group_key
                names = read_names()
                value = {**value, 'groups': [{**group, 'auto_name': names.get(group_key(group['url']), '')} for group in value['groups']]}
                return self.respond(200, value)
            except (OSError, ValueError) as error:
                return self.respond(500, {'error': str(error)})
        self.respond(404, {'error': '找不到頁面'})

    def _read_json_body(self):
        """Validate same-origin and JSON content type, then parse request body."""
        origin = self.headers.get('Origin')
        allowed_origins = {f'http://127.0.0.1:{self.server.server_port}', f'http://localhost:{self.server.server_port}'}
        allowed_origins.update(value.strip() for value in os.getenv('WEB_ALLOWED_ORIGINS', '').split(',') if value.strip())
        if origin and origin not in allowed_origins:
            self.respond(403, {'error': '不允許跨網站儲存設定'})
            return None
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            self.respond(415, {'error': '需要 JSON 格式'})
            return None
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= 65536:
            raise ValueError('設定大小不正確')
        return json.loads(self.rfile.read(length))

    def do_POST(self):
        if self.path not in ('/api/settings', '/api/control'):
            return self.respond(404, {'error': '找不到頁面'})
        try:
            payload = self._read_json_body()
            if payload is None:
                return
            if self.path == '/api/control':
                from app.monitor_status import pause_monitor, resume_monitor
                action = payload.get('action') if isinstance(payload, dict) else None
                if action == 'pause':
                    return self.respond(200, {'ok': True, **pause_monitor()})
                if action == 'resume':
                    return self.respond(200, {'ok': True, **resume_monitor()})
                raise ValueError('無效的控制指令')
            value = save_config(payload)
            self.respond(200, value)
        except (ValueError, TypeError) as error:
            self.respond(400, {'error': str(error)})
        except OSError:
            self.respond(500, {'error': '無法儲存設定，請檢查檔案權限'})


def main():
    parser = argparse.ArgumentParser(description='Facebook monitor settings UI')
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--host', default='127.0.0.1', help='Bind address; use the VM LAN IP for direct LAN access')
    args = parser.parse_args()
    server = HTTPServer((args.host, args.port), Handler)
    print(f'設定頁面：http://{args.host}:{args.port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
