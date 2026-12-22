"""Worker boundary tests; CUDA/model execution is tested on the actual device."""
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen


MIG = "MIG-11111111-2222-3333-4444-555555555555"


def config(root, role="infer"):
    value = dict(role=role, id=f"{role}-1", model_path=str(root / "model"),
                target_cuda_uuid=MIG, protocol_id="worker-contract-1",
                input_tokens=256, output_tokens=64, batch_size=1, seed=20261124,
                listen_port=0, max_steps=10000, checkpoint_dir=str(root / "checkpoint"),
                expected_runtime=False)
    if role == "train":
        value.update(training_mode="lora", lora_rank=8, lora_alpha=16, lora_dropout=0,
                     lora_target_modules=["q_proj", "v_proj"], checkpoint_max_bytes=64 * 1024 * 1024)
    return value


class TinyParameter:
    def __init__(self, count, trainable, dtype="float32"):
        self.count = count
        self.requires_grad = trainable
        self.dtype = dtype

    def numel(self):
        return self.count

    def element_size(self):
        return 4


class TinyAdapter:
    def named_parameters(self):
        return [("base.weight", TinyParameter(1000, False)),
                ("base.q_proj.lora_A.default.weight", TinyParameter(80, True)),
                ("base.v_proj.lora_B.default.weight", TinyParameter(80, True))]

    def save_pretrained(self, destination, **kwargs):
        root = Path(destination)
        (root / "adapter_config.json").write_text('{"peft_type":"LORA","r":8}')
        (root / "adapter_model.safetensors").write_bytes(b"adapter-tensors")

    def state_dict(self):
        raise AssertionError("base model state must never be serialized by this test worker")


class TinyCheckpointTorch:
    class cuda:
        @staticmethod
        def get_rng_state_all():
            return ["cuda-rng-state"]

    @staticmethod
    def get_rng_state():
        return "torch-rng-state"

    @staticmethod
    def save(value, destination):
        Path(destination).write_text(json.dumps(value))


class TinyTokenizer:
    """A bounded real tokenizer contract without a torch dependency."""
    def __len__(self):
        return 130

    def encode(self, text, add_special_tokens=False):
        return [ord(ch) for ch in text]


class TinyEngine:
    def __init__(self):
        self.steps = 0
        self.checkpoints = 0

    def describe(self):
        return dict(backend="cpu-test-engine", actual_cuda_uuid=MIG,
                    reported_sm_count=22, device_count=1, runtime_evidence={"loaded": False})

    def generate(self, input_tokens, output_tokens):
        return dict(output_text="synthetic result", generated_tokens=output_tokens,
                    input_tokens=input_tokens, batch_size=1,
                    output_token_ids=list(range(output_tokens)))

    def train_step(self):
        self.steps += 1
        return {"loss": 1.0 / self.steps, "tokens": 256, "batch_size": 1}

    def save_checkpoint(self, destination, step):
        self.checkpoints += 1
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "training-state.json").write_text(json.dumps({"step": step}))
        return {"path": str(destination), "step": step}


class WorkerTests(unittest.TestCase):
    def worker(self):
        try:
            return importlib.import_module("gpu_util.worker")
        except ImportError as exc:
            self.fail(f"GPU worker implementation is missing: {exc}")

    def test_invalid_config_is_rejected_before_loading_model(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            original = config(Path(td))
            for field, value in (("input_tokens", 0), ("output_tokens", True),
                                 ("max_steps", -1), ("seed", 1.25),
                                 ("target_cuda_uuid", "gpu0"),
                                 ("expected_runtime", "false"), ("role", "unknown")):
                with self.subTest(field=field):
                    with self.assertRaises(ValueError):
                        worker.validate_config({**original, field: value})

    def test_training_config_fixes_lora_and_refuses_full_parameter_checkpoint_mode(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            original = config(Path(td), "train")
            for field, value in (("training_mode", "full"), ("lora_rank", 16),
                                 ("lora_alpha", 8), ("lora_dropout", 0.1),
                                 ("lora_target_modules", ["q_proj"]),
                                 ("checkpoint_max_bytes", 0)):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    worker.validate_config({**original, field: value})

    def test_actual_trainable_counts_require_only_nonempty_qv_adapters_and_fit_disk_budget(self):
        worker = self.worker()
        params = [("model.weight", TinyParameter(1000, False)),
                  ("model.q_proj.lora_A.default.weight", TinyParameter(80, True)),
                  ("model.q_proj.lora_B.default.weight", TinyParameter(160, True)),
                  ("model.v_proj.lora_A.default.weight", TinyParameter(80, True)),
                  ("model.v_proj.lora_B.default.weight", TinyParameter(64, True))]
        summary = worker.parameter_summary(params, require_lora=True, checkpoint_max_bytes=64 * 1024 * 1024)
        self.assertEqual(summary["trainable_parameters"], 384)
        self.assertEqual(summary["total_parameters"], 1384)
        self.assertLess(summary["checkpoint_estimated_upper_bytes"], 64 * 1024 * 1024)
        with self.assertRaises(ValueError):
            worker.parameter_summary([("weight", TinyParameter(1000, False))], require_lora=True)
        with self.assertRaises(ValueError):
            worker.parameter_summary(params + [("base.other", TinyParameter(1, True))], require_lora=True)
        with self.assertRaises(ValueError):
            worker.parameter_summary(params, require_lora=True, checkpoint_max_bytes=1024)

    def test_lora_checkpoint_retains_adapter_optimizer_rng_and_no_base_weights(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            engine = worker.TorchEngine.__new__(worker.TorchEngine)
            engine.config = worker.validate_config(config(root, "train"))
            engine.model = TinyAdapter()
            engine.optimizer = type("Optimizer", (), {"state_dict": lambda self: {"state": {"adam_step": 3}}})()
            engine.torch = TinyCheckpointTorch()
            engine.identity = {"assets": [{"name": "model.safetensors", "sha256": "a" * 64}]}
            result = engine.save_checkpoint(root / "checkpoint", 3)
            stored = json.loads((root / "checkpoint/training-state.pt").read_text())
            self.assertNotIn("model", stored)
            self.assertEqual(stored["step"], 3)
            self.assertEqual(stored["optimizer"]["state"]["adam_step"], 3)
            self.assertEqual(stored["cuda_rng_state"], ["cuda-rng-state"])
            self.assertTrue((root / "checkpoint/adapter_model.safetensors").is_file())
            self.assertFalse(result["base_weights_included"])
            actual_bytes = sum(path.stat().st_size for path in (root / "checkpoint").iterdir())
            self.assertEqual(result["bytes"], actual_bytes)
            self.assertLess(actual_bytes, 64 * 1024 * 1024)

    def test_describe_training_marks_parameter_counts_as_not_observed(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conf = root / "config.json"
            conf.write_text(json.dumps(config(root, "train")))
            proc = subprocess.run([sys.executable, "-m", "gpu_util.worker", "train",
                                   "--config", str(conf), "--output", str(root / "out"), "--describe"],
                                  env=dict(os.environ, PYTHONPATH=str(Path(__file__).parents[1])),
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads(proc.stdout)
            self.assertIsNone(result["trainable_parameters"])
            self.assertEqual(result["parameter_counts_status"], "not_observed_model_not_loaded")

    def test_tokenizer_produced_synthetic_ids_are_fixed_length_and_reproducible(self):
        worker = self.worker()
        first = worker.synthetic_token_ids(TinyTokenizer(), 256, 17)
        self.assertEqual(len(first), 256)
        self.assertEqual(first, worker.synthetic_token_ids(TinyTokenizer(), 256, 17))
        self.assertNotEqual(first, worker.synthetic_token_ids(TinyTokenizer(), 256, 18))
        self.assertTrue(all(type(token) is int and 0 <= token < 130 for token in first))

    def test_describe_does_not_import_torch_or_create_output(self):
        self.worker()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conf = root / "config.json"
            conf.write_text(json.dumps(config(root)))
            (root / "sitecustomize.py").write_text(
                "import builtins\noriginal=builtins.__import__\n"
                "def guarded(name,*args,**kwargs):\n"
                "    if name.split('.')[0] in ('torch','transformers','numpy'):\n"
                "        raise RuntimeError('GPU import during describe: '+name)\n"
                "    return original(name,*args,**kwargs)\n"
                "builtins.__import__=guarded\n")
            env = dict(os.environ, PYTHONPATH=str(root) + os.pathsep + str(Path(__file__).parents[1]))
            proc = subprocess.run([sys.executable, "-m", "gpu_util.worker", "infer",
                                   "--config", str(conf), "--output", str(root / "output"),
                                   "--describe"], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads(proc.stdout)
            self.assertEqual(result["role"], "infer")
            self.assertEqual(result["input_kind"], "synthetic_tokenizer_ids")
            self.assertFalse((root / "output").exists())

    def test_actual_identity_mismatch_prevents_ready(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            engine = TinyEngine()
            engine.describe = lambda: {"actual_cuda_uuid": "GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                                       "reported_sm_count": 188, "device_count": 1}
            app = worker.WorkerApplication(config(Path(td)), Path(td) / "out", engine)
            with self.assertRaises(ValueError):
                app.start()
            self.assertFalse(app.snapshot()["ready"])

    def test_expected_runtime_requires_mapped_shim_and_current_process_identity(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conf = {**config(root), "expected_runtime": True}
            app = worker.WorkerApplication(conf, root / "out", TinyEngine())
            with self.assertRaises(ValueError):
                app.start()
            self.assertFalse(app.snapshot()["ready"])

    def test_nonfinite_training_loss_fails_without_claiming_progress(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            engine = TinyEngine()
            engine.train_step = lambda: {"loss": float("nan"), "tokens": 256, "batch_size": 1}
            app = worker.WorkerApplication(config(root, "train"), root / "out", engine)
            app.start()
            deadline = time.monotonic() + 2
            while app.snapshot()["phase"] != "failed" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(app.snapshot()["phase"], "failed")
            self.assertEqual(app.snapshot()["step"], 0)
            self.assertEqual(app.snapshot()["error_count"], 1)
            app.stop("test_cleanup")

    def test_inference_fails_if_backend_reports_different_input_or_batch_count(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            engine = TinyEngine()
            engine.generate = lambda *_: {"generated_tokens": 64, "output_token_ids": [1] * 64,
                                          "input_tokens": 128, "batch_size": 2, "output_text": "wrong workload"}
            app = worker.WorkerApplication(config(root), root / "out", engine)
            app.start()
            with self.assertRaises(ValueError):
                app.generate({"request_id": "wrong-work", "input_tokens": 256, "output_tokens": 64})
            self.assertEqual(app.snapshot()["completed_requests"], 0)
            app.stop("test_cleanup")

    def test_http_reports_real_request_progress_and_rejects_wrong_token_budget(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            app = worker.WorkerApplication(config(Path(td)), Path(td) / "out", TinyEngine())
            app.start()
            server = worker.build_server(app, ("127.0.0.1", 0))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(base + "/health", timeout=2) as response:
                    self.assertTrue(json.load(response)["ready"])
                payload = {"request_id": "request-1", "input_tokens": 256, "output_tokens": 64}
                req = Request(base + "/generate", data=json.dumps(payload).encode(),
                              headers={"Content-Type": "application/json"}, method="POST")
                with urlopen(req, timeout=2) as response:
                    generated = json.load(response)
                self.assertEqual(generated["generated_tokens"], 64)
                self.assertEqual(generated["request_id"], "request-1")
                self.assertGreater(generated["latency_ms"], 0)
                with urlopen(base + "/status", timeout=2) as response:
                    status = json.load(response)
                self.assertEqual(status["completed_requests"], 1)
                self.assertGreater(status["last_progress_monotonic_ns"], 0)
                bad = Request(base + "/generate", data=json.dumps({**payload, "output_tokens": 63}).encode(),
                              headers={"Content-Type": "application/json"}, method="POST")
                with self.assertRaises(HTTPError) as error:
                    urlopen(bad, timeout=2)
                self.assertEqual(error.exception.code, 400)
                self.assertEqual(app.snapshot()["completed_requests"], 1)
                rows = [json.loads(line) for line in (Path(td) / "out/responses.jsonl").read_text().splitlines()]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["generated_tokens"], 64)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                app.stop("test_cleanup")

    def test_short_generation_is_error_not_success(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            engine = TinyEngine()
            engine.generate = lambda *_: {"generated_tokens": 5, "output_token_ids": [1] * 5,
                                          "input_tokens": 256, "output_text": "early eos"}
            app = worker.WorkerApplication(config(Path(td)), Path(td) / "out", engine)
            app.start()
            with self.assertRaises(ValueError):
                app.generate({"request_id": "short", "input_tokens": 256, "output_tokens": 64})
            self.assertEqual(app.snapshot()["completed_requests"], 0)
            self.assertEqual(app.snapshot()["error_count"], 1)
            app.stop("test_cleanup")

    def test_training_persists_loss_step_and_checkpoint_on_stop(self):
        worker = self.worker()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conf = {**config(root, "train"), "max_steps": 2}
            engine = TinyEngine()
            app = worker.WorkerApplication(conf, root / "out", engine)
            app.start()
            deadline = time.monotonic() + 2
            while app.snapshot()["phase"] != "completed" and time.monotonic() < deadline:
                time.sleep(0.01)
            status = app.snapshot()
            self.assertEqual(status["step"], 2)
            self.assertEqual(status["finish_reason"], "max_steps")
            self.assertFalse(status["ready"])
            self.assertEqual(engine.checkpoints, 1)
            checkpoint = json.loads((root / "checkpoint/training-state.json").read_text())
            self.assertEqual(checkpoint["step"], 2)
            rows = [json.loads(line) for line in (root / "out/train-steps.jsonl").read_text().splitlines()]
            self.assertEqual([row["loss"] for row in rows], [1.0, 0.5])
            self.assertEqual(json.loads((root / "out/state.json").read_text())["step"], 2)
            app.stop("test_cleanup")
            self.assertEqual(engine.checkpoints, 1)


if __name__ == "__main__":
    unittest.main()
