"""Forward one ephemeral Codex invocation; retain only its reported model tag."""
import http.server
import json
import re
import secrets
import subprocess
import sys
import threading


def model_tags(payload):
    models=set()
    for resource in payload.get("resourceMetrics",[]):
        for scope in resource.get("scopeMetrics",[]):
            for metric in scope.get("metrics",[]):
                for kind in ("sum","histogram","gauge","exponentialHistogram","summary"):
                    for point in metric.get(kind,{}).get("dataPoints",[]):
                        for attr in point.get("attributes",[]):
                            if attr.get("key")=="model":
                                name=attr.get("value",{}).get("stringValue","")
                                if re.fullmatch(r"[a-zA-Z0-9._/-]{1,128}",name):
                                    models.add(name)
    return models


def main():
    models=set()
    route="/"+secrets.token_urlsafe(24)
    class Receiver(http.server.BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_POST(self):
            if self.path!=route:
                self.send_error(404);return
            size=int(self.headers.get("Content-Length",0))
            if not 0<size<=8*1024*1024:
                self.send_error(413);return
            try:
                models.update(model_tags(json.loads(self.rfile.read(size))))
            except (ValueError,TypeError,AttributeError):
                self.send_error(400);return
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.end_headers()
            self.wfile.write(b"{}")
    args=sys.argv[1:]
    try:
        server=http.server.HTTPServer(("127.0.0.1",0),Receiver)
    except OSError:
        return subprocess.call(["codex",*args])
    with server:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        endpoint=f"http://127.0.0.1:{server.server_port}{route}"
        config='otel.metrics_exporter={otlp-http={endpoint="'+endpoint+'",protocol="json"}}'
        result=subprocess.call(["codex",*args[:-1],"-c",config,args[-1]])
        if len(models)==1:
            print(json.dumps({"type":"mrassistant.model","model":models.pop()}),flush=True)
        return result


if __name__=="__main__":
    sys.exit(main())
