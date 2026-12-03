"""Standalone, network-free Chinese trace viewer."""
import json
from pathlib import Path


def render_viewer(data):
    payload=json.dumps(data,ensure_ascii=False,default=str).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    template=Path(__file__).with_name('viewer.html').read_text()
    return template.replace('__TRACE_DATA__',payload)


def write_viewer(data, path):
    Path(path).write_text(render_viewer(data),encoding='utf-8')
