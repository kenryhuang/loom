import base64
import hashlib
import json
import random
import struct
import sys
import zlib

import pytest

from loom.browser.scenarios import OBSERVATION_SCHEMA, SCENARIO_SCHEMA, validate_scenario
from loom.llm import ImagePart, LlmMessage, OpenAIProvider
from loom.runtime.checkpoints import decode, encode, plain
from loom.service.artifacts import ServiceArtifacts
from loom.service.contracts import ServiceError
from loom.tasks.assembly import TaskAssembly
from loom.tasks.request import TaskRequest


def png(width=128, height=128, noise=False, color=(255, 0, 0)):
    def chunk(kind, value):
        return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))

    rng = random.Random(42)
    pixels = b"".join(b"\0" + (rng.randbytes(width * 3) if noise else bytes(color) * width) for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def spec(root):
    return {"session_environment": {"plugin": "session", "resources": [{"id": "workspace", "kind": "directory", "uri": str(root)}]},
            "tools": {"collections": ["filesystem", "shell", "task_control", "browser"]}}


def scene(**changes):
    return {"id": "test-scene", "preview": {"argv": [sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"], "route": "/"},
            "ready_selector": "#ready", "captures": [{"id": "overview"}], **changes}


def test_binary_artifact_upload_is_bounded_owned_and_integrity_checked(tmp_path):
    store = ServiceArtifacts(tmp_path)
    raw = png(256, 256, noise=True)
    identifier = store.begin_upload("worker-a", hashlib.sha256(raw).hexdigest(), len(raw), "image/png", "screenshot")
    with pytest.raises(ServiceError, match="belong"):
        store.upload("worker-b", identifier, offset=0, data="")
    with pytest.raises(ServiceError, match="chunk"):
        store.upload("worker-a", identifier, offset=0, data="x" * 65537)
    with pytest.raises(ServiceError, match="offset"):
        store.upload("worker-a", identifier, offset=10, data="")
    for offset in range(0, len(raw), 49152):
        store.upload("worker-a", identifier, offset=offset, data=base64.b64encode(raw[offset:offset + 49152]).decode())
    ref = store.upload("worker-a", identifier, finish=True)
    assert ref["media_type"] == "image/png"
    assert store.read(ref["sha256"]) == raw
    text = store.publish({"answer": "existing JSON"}, "report")
    assert json.loads(store.read(text["sha256"])) == {"answer": "existing JSON"}
    (tmp_path / ref["relative_path"]).write_bytes(b"corrupt")
    with pytest.raises(ServiceError, match="integrity"):
        store.read(ref["sha256"])


def test_image_messages_checkpoint_without_binary_and_materialize_only_at_provider(tmp_path):
    store = ServiceArtifacts(tmp_path)
    raw = png()
    part = ImagePart(store.publish_bytes(raw), 128, 128)
    message = LlmMessage("user", "Inspect", images=(part,))
    assert decode(encode(message)) == message
    assert "base64" not in json.dumps(plain(message))
    provider = OpenAIProvider(model="vision", api_key="test", input_modalities=("text", "image"), image_reader=store.read)
    body = provider._request_body([message], None, None, stream=False)
    assert body["messages"][0]["content"][1]["image_url"]["url"].endswith(base64.b64encode(raw).decode())
    with pytest.raises(ValueError, match="image-capable"):
        OpenAIProvider(model="text-only", api_key="test")._request_body([message], None, None, stream=False)


@pytest.mark.parametrize("change", [{"steps": [{"action": "evaluate", "value": "evil()"}]}, {"captures": [{}] * 5},
                                   {"assertions": [{"id": "count", "kind": "count", "selector": "div", "expected": "8"}]}])
def test_invalid_browser_scenarios_are_rejected_before_execution(change):
    with pytest.raises(ValueError):
        validate_scenario(scene(**change))


def test_native_browser_contract_enforces_one_target_and_observe_needs_only_page_id():
    from jsonschema import Draft202012Validator

    from loom.llm.structured import native_schema

    def native_value(schema, value):
        # Simulate all keys required by provider strict output, unused keys null.
        if isinstance(value, dict):
            return {k: native_value(v, value[k]) if k in value else None for k, v in schema["properties"].items()}
        if isinstance(value, list):
            return [native_value(schema['items'], v) for v in value]
        return value

    validator = Draft202012Validator(native_schema(SCENARIO_SCHEMA))
    preview = native_value(SCENARIO_SCHEMA, scene())
    validator.validate(preview)
    external = native_value(SCENARIO_SCHEMA, {"url": "https://example.com"})
    validator.validate(external)
    preview['url'] = 'http://localhost:5173'
    assert not validator.is_valid(preview)
    assert not validator.is_valid(native_value(SCENARIO_SCHEMA, {}))
    with pytest.raises(ValueError, match='exactly one'):
        validate_scenario(preview)
    with pytest.raises(ValueError, match=r'preview.argv must include \{port\}'):
        validate_scenario(scene(preview={'argv': ['npm', 'run', 'dev']}))
    Draft202012Validator(OBSERVATION_SCHEMA).validate({'page_id': 'already-open'})




@pytest.mark.asyncio
async def test_real_canvas_multiframe_capture_and_candidate_membership_binding(tmp_path):
    pytest.importorskip("playwright")
    (tmp_path / "index.html").write_text('''<div id="ready">Canvas scene</div><canvas width="320" height="240"></canvas><script>
      const c=document.querySelector('canvas'),gl=c.getContext('webgl');
      function draw(){gl.clearColor(.3,.2,.6,1);gl.clear(gl.COLOR_BUFFER_BIT);requestAnimationFrame(draw)} draw();</script>''')
    assembly = TaskAssembly(TaskRequest("Observe scene", workspace=tmp_path, task_spec=spec(tmp_path)), plan_mode="off")
    try:
        bundle, images, ref = await assembly.browser.capture(scene(canvas=True, captures=[{"id": "first", "selector": "canvas"},
                                                                                        {"id": "later", "selector": "canvas", "after_ms": 50}]))
        assert len(images) == len(bundle["frames"]) == 2
        assert bundle["canvas"][0]["webgl"] is True
        assert bundle["canvas"][0]["context_lost"] is False
        assert assembly.read_artifact(ref["sha256"])["source_binding"]["digest"]
        assert assembly.read_image(images[0].artifact["sha256"]).startswith(b"\x89PNG")
        automatic = scene(canvas=True)
        automatic.pop('captures')
        observed, _, _ = await assembly.browser.capture(automatic)
        assert [f['id'] for f in observed['frames']] == ['viewport', 'viewport-later']
        assert observed['frames'][1]['captured_at'] - observed['frames'][0]['captured_at'] >= 1
        (tmp_path / "unexpected.js").write_text("changed")
        with pytest.raises(ValueError, match="membership"):
            assembly.browser.validate_binding(bundle["source_binding"])
    finally:
        await assembly.close()
    assert assembly.browser.client.process is None


@pytest.mark.asyncio
async def test_loaded_framework_probe_reports_actual_duplicates_and_hidden_objects(tmp_path):
    pytest.importorskip('playwright')
    (tmp_path / '@react-three_fiber.js').write_text('export const _roots = new Map();')
    (tmp_path / 'index.html').write_text('''<canvas id="ready" width="320" height="240"></canvas><script type="module">
      import {_roots} from './@react-three_fiber.js'; const c=document.querySelector('canvas');
      const gl=c.getContext('webgl'); gl.clearColor(.2,.3,.4,1); gl.clear(gl.COLOR_BUFFER_BIT);
      const mesh=(name,visible=true)=>({isMesh:true,visible,name,geometry:{type:'SphereGeometry',parameters:{radius:1}},
        material:{map:{image:{src:location.origin+'/textures/earth.jpg'}}},children:[]});
      const scene={children:[mesh('one'),mesh('duplicate'),{visible:false,children:[mesh('hidden')]}]};
      _roots.set(c,{store:{getState:()=>({scene})}});</script>''')
    assembly = TaskAssembly(TaskRequest('Inspect scene', workspace=tmp_path, task_spec=spec(tmp_path)), plan_mode='off')
    try:
        bundle, _, _ = await assembly.browser.capture(scene(captures=[{'id': 'scene', 'after_ms': 300}]))
        facts = bundle['framework_facts']
        assert facts['complete'] and facts['mesh_count'] == 3
        assert facts['visible_geometry_counts'] == {'SphereGeometry': 2}
        assert facts['visible_texture_occurrences'] == {'/textures/earth.jpg': 2}
        assert any(row['name'] == 'hidden' and not row['visible_in_scene'] for row in facts['meshes'])
        assert bundle['frames'][0]['framework_facts'] == facts
    finally:
        await assembly.close()


@pytest.mark.asyncio
async def test_auto_capture_waits_for_async_canvas_and_suspended_scene(tmp_path):
    pytest.importorskip('playwright')
    (tmp_path / '@react-three_fiber.js').write_text('export const _roots = new Map();')
    (tmp_path / 'index.html').write_text('''<div id="ready">UI is ready before the scene</div><script type="module">
      import {_roots} from './@react-three_fiber.js';
      const canvas = document.createElement('canvas'); canvas.width=320; canvas.height=240;
      document.body.append(canvas);
      const scene={children:[]}; _roots.set(canvas,{store:{getState:()=>({scene})}});
      setTimeout(()=>{
        const gl=canvas.getContext('webgl'); gl.clearColor(0,0,0,1); gl.clear(gl.COLOR_BUFFER_BIT);
        setTimeout(()=>{
          scene.children.push({isMesh:true,geometry:{type:'SphereGeometry'},children:[]});
          function draw(){gl.clearColor(0,.8,.2,1);gl.clear(gl.COLOR_BUFFER_BIT);requestAnimationFrame(draw)} draw();
        },700);
      },900);
    </script>''')
    assembly = TaskAssembly(TaskRequest('Inspect async WebGL', workspace=tmp_path, task_spec=spec(tmp_path)), plan_mode='off')
    try:
        scenario = scene()
        scenario.pop('captures')  # No explicit canvas hint: reproduce the original race.
        bundle, images, _ = await assembly.browser.capture(scenario)
        assert bundle['readiness']['status'] == 'ready'
        assert [f['id'] for f in bundle['frames']] == ['viewport', 'viewport-later']
        assert len(images) == 2
        for frame in bundle['frames']:
            assert frame['canvas'][0]['webgl']
            assert frame['canvas'][0]['render_calls'] > 0
            assert frame['framework_facts']['mesh_count'] == 1
    finally:
        await assembly.close()


@pytest.mark.asyncio
async def test_readiness_timeout_is_bounded_and_reported(tmp_path):
    from loom.browser.readiness import wait_for_render
    from loom.browser.worker import BrowserWorker

    pytest.importorskip('playwright')
    worker = BrowserWorker()
    try:
        await worker.start()
        page = await worker.browser.new_page()
        await page.set_content('<canvas></canvas>')
        await page.evaluate("window.__loomCanvasState=()=>[{visible:true,width:300,height:150,kind:'uninitialized'}]")
        status = await wait_for_render(page, canvas_required=True, timeout_seconds=0.7)
        assert status['status'] == 'timed_out'
        assert status['phase'] == 'canvas_initialization'
        assert status['waited_seconds'] < 2
    finally:
        await worker.close()


def test_capture_deadline_covers_cold_preview_start_and_render():
    # A capture pays for: preview dev-server cold start + Chromium launch + render + assertions
    # (worker RPC). The tool deadline must cover the whole sequence with margin.
    from types import SimpleNamespace

    from loom.browser.tools import BrowserCollection

    refs = {binding.ref.id: binding.ref for binding in BrowserCollection(SimpleNamespace(workspace=None)).bindings()}
    assert refs["browser_capture"].timeout_ms >= 180_000


@pytest.mark.asyncio
async def test_capture_worker_call_gets_extended_timeout_for_preview_cold_start(monkeypatch):
    from types import SimpleNamespace

    import loom.browser.tools as tools

    calls = []

    class FakeClient:
        async def call(self, value, options=None, **kwargs):
            calls.append(kwargs.get("timeout"))
            return {"frames": [], "assertions": [], "page_errors": []}

        async def close(self):
            pass

    monkeypatch.setattr(tools, "BrowserClient", FakeClient)
    collection = tools.BrowserCollection(SimpleNamespace(workspace=None))
    collection.prepare = lambda scenario, *, verification=False: dict(scenario)
    collection.validate_binding = lambda binding: None
    collection.retain = lambda result, scenario, binding=None: ({"frames": []}, [], "ref")

    await collection.capture({"id": "x", "url": "http://127.0.0.1:9/"})
    assert calls and calls[0] >= 120


