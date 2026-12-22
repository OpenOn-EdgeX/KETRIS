"""Actual Qwen GPU load worker with auditable progress and a small HTTP API.

Only the real execution path imports torch/transformers.  ``--describe`` is a
CPU-only configuration inspection, not evidence of GPU execution.  Inputs are
explicitly synthetic, deterministic tokenizer-produced token IDs; these trials
measure resource use and do not evaluate model accuracy.
"""
import argparse
import ctypes
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import random
import re
import signal
import socket
import threading
import time
import traceback
import uuid


_UUID = re.compile(r"^(GPU|MIG)-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_POLICY_ENV = ("CUDA_VISIBLE_DEVICES", "CUDA_MPS_ACTIVE_THREAD_PERCENTAGE",
               "CUDA_MPS_PIPE_DIRECTORY", "LD_PRELOAD", "BLESS_SPACE_MODE",
               "BLESS_TIME_START_GATED", "BLESS_TIME_WC", "KETRIS_TIME_WEIGHT",
               "KETRIS_ALLOCATION_ID", "KETRIS_DEVICE_INFO_LOG", "BLESS_STATS_LOG")


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _json_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_config(config):
    if not isinstance(config, dict):
        raise ValueError("worker config must be an object")
    result = dict(config)
    for key in ("id", "model_path", "target_cuda_uuid", "protocol_id", "checkpoint_dir"):
        if not isinstance(result.get(key), str) or not result[key].strip():
            raise ValueError(f"{key} must be a nonempty string")
    if not _UUID.fullmatch(result["target_cuda_uuid"]):
        raise ValueError("target_cuda_uuid must be a canonical GPU/MIG UUID")
    if result.get("role") not in ("train", "infer"):
        raise ValueError("role must be train or infer")
    for key in ("input_tokens", "output_tokens", "batch_size", "max_steps"):
        if type(result.get(key)) is not int or result[key] <= 0:
            raise ValueError(f"{key} must be a positive integer")
    if type(result.get("seed")) is not int or not 0 <= result["seed"] < 2**32:
        raise ValueError("seed must be an integer in [0, 2**32)")
    if type(result.get("listen_port")) is not int or not 0 <= result["listen_port"] <= 65535:
        raise ValueError("listen_port must be an integer in [0, 65535]")
    if type(result.get("expected_runtime")) is not bool:
        raise ValueError("expected_runtime must be a boolean")
    if result["role"] == "train":
        if result.get("training_mode") != "lora":
            raise ValueError("training_mode must be lora; full-model checkpoints exceed trial disk budget")
        for key, expected in (("lora_rank", 8), ("lora_alpha", 16)):
            if type(result.get(key)) is not int or result[key] != expected:
                raise ValueError(f"{key} must be fixed at {expected}")
        if type(result.get("lora_dropout")) not in (int, float) or result["lora_dropout"] != 0:
            raise ValueError("lora_dropout must be fixed at zero")
        if result.get("lora_target_modules") != ["q_proj", "v_proj"]:
            raise ValueError("lora_target_modules must be q_proj and v_proj")
        result.setdefault("checkpoint_max_bytes", 64 * 1024 * 1024)
        if type(result["checkpoint_max_bytes"]) is not int or not 0 < result["checkpoint_max_bytes"] <= 64 * 1024 * 1024:
            raise ValueError("checkpoint_max_bytes must be 1..67108864")
    if "expected_runtime_sha256" in result and not re.fullmatch(r"[0-9a-f]{64}", str(result["expected_runtime_sha256"])):
        raise ValueError("expected_runtime_sha256 must be a SHA256 hex string")
    if "learning_rate" in result and (isinstance(result["learning_rate"], bool)
                                       or not isinstance(result["learning_rate"], (int, float))
                                       or not math.isfinite(result["learning_rate"])
                                       or result["learning_rate"] <= 0):
        raise ValueError("learning_rate must be a finite positive number")
    return result


def parameter_summary(named_parameters, require_lora=False, checkpoint_max_bytes=64 * 1024 * 1024):
    """Count actual tensors and reject an unfrozen/empty LoRA training setup."""
    total = trainable = 0
    names = []
    dtypes = {}
    for name, parameter in named_parameters:
        count = int(parameter.numel())
        total += count
        if parameter.requires_grad:
            trainable += count
            names.append(name)
            dtype = str(parameter.dtype)
            dtypes[dtype] = dtypes.get(dtype, 0) + count
    # Adapter weights + AdamW's two moments are normally <=12 bytes/element.
    # 32 bytes/element plus 8MiB also budget serialization and RNG metadata.
    upper_bytes = trainable * 32 + 8 * 1024 * 1024
    if total <= 0:
        raise ValueError("model has no actual parameters")
    if require_lora:
        if not 0 < trainable < total:
            raise ValueError("LoRA requires nonempty adapters and frozen base parameters")
        if any(not re.search(r"\.(q_proj|v_proj)\.lora_[AB]\.", name) for name in names):
            raise ValueError("only q_proj/v_proj LoRA A/B parameters may be trainable")
        if not all(any(f".{target}.lora_" in name for name in names) for target in ("q_proj", "v_proj")):
            raise ValueError("both q_proj and v_proj adapters must be trainable")
        if upper_bytes > checkpoint_max_bytes:
            raise ValueError("actual trainable parameters exceed checkpoint disk budget")
    return {"total_parameters": total, "trainable_parameters": trainable,
            "trainable_parameter_names": names, "trainable_parameter_dtypes": dtypes,
            "checkpoint_estimated_upper_bytes": upper_bytes if require_lora else 0}


def synthetic_token_ids(tokenizer, count, seed):
    """Produce exactly count IDs using the tokenizer, never raw vocabulary RNG."""
    if type(count) is not int or count <= 0:
        raise ValueError("token count must be positive")
    rng = random.Random(seed)
    words = ("edge", "compute", "memory", "model", "training", "inference",
             "resource", "queue", "partition", "tensor", "device", "schedule")
    text = "Synthetic resource utilization benchmark. " + " ".join(rng.choice(words) for _ in range(count))
    ids = list(tokenizer.encode(text, add_special_tokens=False))
    if not ids or any(type(token) is not int or token < 0 or token >= len(tokenizer) for token in ids):
        raise ValueError("tokenizer returned empty or out-of-vocabulary input")
    return (ids * ((count + len(ids) - 1) // len(ids)))[:count]


def _driver_identity(torch, target_uuid):
    """Read UUID bytes from CUDA driver v2; the configured UUID is never echoed.

    cuDeviceGetUuid_v2 returns MIG-unique UUID bytes.  UUID bytes do not encode
    the printable GPU/MIG prefix, so only that type prefix comes from the
    validated expected device kind.  Equality still compares all driver bytes.
    """
    driver = ctypes.CDLL("libcuda.so.1")
    device = ctypes.c_int()
    raw = (ctypes.c_ubyte * 16)()
    driver.cuInit.argtypes = [ctypes.c_uint]
    driver.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
    driver.cuDeviceGetUuid_v2.argtypes = [ctypes.c_void_p, ctypes.c_int]
    for name, args in (("cuInit", (0,)), ("cuDeviceGet", (ctypes.byref(device), 0)),
                       ("cuDeviceGetUuid_v2", (ctypes.byref(raw), device))):
        result = getattr(driver, name)(*args)
        if result != 0:
            raise RuntimeError(f"{name} failed with CUDA driver status {result}")
    actual = target_uuid.split("-", 1)[0] + "-" + str(uuid.UUID(bytes=bytes(raw)))
    return {"actual_cuda_uuid": actual, "cuda_uuid_source": "cuDeviceGetUuid_v2",
            "reported_sm_count": int(torch.cuda.get_device_properties(0).multi_processor_count),
            "device_count": int(torch.cuda.device_count()),
            "device_name": torch.cuda.get_device_name(0)}


def _runtime_evidence():
    """Record mapped shim files, not merely LD_PRELOAD intent."""
    mapped = set()
    try:
        for line in Path("/proc/self/maps").read_text().splitlines():
            fields = line.split(maxsplit=5)
            if len(fields) == 6 and "libbless" in Path(fields[5]).name:
                mapped.add(fields[5])
    except OSError:
        pass
    files = []
    for name in sorted(mapped):
        path = Path(name)
        try:
            files.append({"path": name, "sha256": _sha256(path)})
        except OSError as exc:
            files.append({"path": name, "error": type(exc).__name__})
    info_path = Path(os.environ.get("KETRIS_DEVICE_INFO_LOG", "/tmp/device.json"))
    info = None
    try:
        info = json.loads(info_path.read_text())
    except (OSError, ValueError):
        pass
    return {"loaded": bool(files) and all("sha256" in row for row in files),
            "mapped_libraries": files, "device_info_path": str(info_path), "device_info": info,
            "policy_environment": {key: os.environ.get(key) for key in _POLICY_ENV}}


def _runtime_stats():
    path = Path(os.environ.get("BLESS_STATS_LOG", "/tmp/feed.log"))
    result = {"available": False, "source": str(path), "observed_at": utc_now()}
    # Querying this worker's own socket is read-only; it emits the runtime's
    # actual accounting to its existing stats log. Never synthesise credits.
    sock_path = path.parent / f"bless-{os.getpid()}.sock"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.settimeout(0.1)
            channel.sendto(b"time_stats", str(sock_path))
    except OSError:
        pass
    try:
        stat = path.stat()
        with path.open("rb") as stream:
            stream.seek(max(0, stat.st_size - 4096))
            tail = stream.read().decode(errors="replace")
        rows = re.findall(r"total=(\d+) kernels=(\d+) credit=(-?\d+)", tail)
        if rows:
            charged, kernels, credit = map(int, rows[-1])
            result.update(available=True, charged_us=charged, kernels=kernels, credit_us=credit,
                          file_mtime_ns=stat.st_mtime_ns, age_s=max(0.0, time.time() - stat.st_mtime))
    except OSError:
        pass
    return result


class TorchEngine:
    """Frozen-base BF16 LoRA training or fixed-token greedy decoding."""
    def __init__(self, config):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        torch.set_num_threads(1)
        torch.set_num_interop_threads(1)
        self.config = config
        self.torch = torch
        if not torch.cuda.is_available() or torch.cuda.device_count() != 1:
            raise RuntimeError("exactly one actual CUDA device must be visible")
        torch.manual_seed(config["seed"])
        torch.cuda.manual_seed_all(config["seed"])
        self.tokenizer = AutoTokenizer.from_pretrained(config["model_path"], local_files_only=True)
        self.input_ids_list = synthetic_token_ids(self.tokenizer, config["input_tokens"], config["seed"])
        self.model = AutoModelForCausalLM.from_pretrained(
            config["model_path"], torch_dtype=torch.bfloat16, attn_implementation="eager",
            local_files_only=True).to("cuda")
        self.inputs = torch.tensor([self.input_ids_list] * config["batch_size"], dtype=torch.long, device="cuda")
        self.mask = torch.ones_like(self.inputs)
        self.optimizer = None
        if config["role"] == "train":
            from peft import LoraConfig, TaskType, get_peft_model
            self.model.requires_grad_(False)
            self.model = get_peft_model(self.model, LoraConfig(
                r=config["lora_rank"], lora_alpha=config["lora_alpha"],
                lora_dropout=config["lora_dropout"], target_modules=config["lora_target_modules"],
                bias="none", task_type=TaskType.CAUSAL_LM))
            parameters = parameter_summary(self.model.named_parameters(), require_lora=True,
                                           checkpoint_max_bytes=config["checkpoint_max_bytes"])
            self.model.train()
            self.optimizer = torch.optim.AdamW([p for p in self.model.parameters() if p.requires_grad],
                                              lr=config.get("learning_rate", 1e-5))
        else:
            self.model.requires_grad_(False)
            self.model.eval()
            parameters = parameter_summary(self.model.named_parameters())
        torch.cuda.synchronize()
        self.identity = _driver_identity(torch, config["target_cuda_uuid"])
        self.identity.update(backend="torch-transformers-cuda", torch_version=torch.__version__,
                             cuda_version=torch.version.cuda, dtype="bfloat16", attention="eager",
                             input_kind="synthetic_tokenizer_ids", input_token_ids_sha256=_json_digest(self.input_ids_list),
                             input_token_ids=self.input_ids_list, runtime_evidence=_runtime_evidence(),
                             assets=self._asset_manifest(Path(config["model_path"])))
        self.identity.update(parameters, training_mode=config.get("training_mode", "inference"),
                             parameter_counts_status="observed_from_model_tensors")

    @staticmethod
    def _asset_manifest(root):
        records = []
        names = ("config.json", "generation_config.json", "tokenizer.json", "tokenizer_config.json",
                 "vocab.json", "merges.txt")
        for path in sorted({*(root / name for name in names), *root.glob("*.safetensors"),
                            *root.glob("*.safetensors.index.json")}):
            if path.is_file():
                records.append({"name": path.name, "bytes": path.stat().st_size, "sha256": _sha256(path)})
        return records

    def describe(self):
        return {**self.identity,'torch_cpu_threads':self.torch.get_num_threads(),
                'torch_interop_threads':self.torch.get_num_interop_threads()}

    def train_step(self):
        torch = self.torch
        self.optimizer.zero_grad(set_to_none=True)
        output = self.model(input_ids=self.inputs, attention_mask=self.mask, labels=self.inputs,
                            use_cache=False)
        if not bool(torch.isfinite(output.loss).item()):
            raise RuntimeError("training produced nonfinite loss")
        output.loss.backward()
        self.optimizer.step()
        torch.cuda.synchronize()
        return {"loss": float(output.loss.detach().float().item()),
                "tokens": self.config["input_tokens"] * self.config["batch_size"],
                "batch_size": self.config["batch_size"]}

    def generate(self, input_tokens, output_tokens):
        if input_tokens != self.config["input_tokens"] or output_tokens != self.config["output_tokens"]:
            raise ValueError("request token counts differ from frozen worker config")
        with self.torch.inference_mode():
            pad_token_id = self.tokenizer.pad_token_id
            if pad_token_id is None:
                pad_token_id = self.tokenizer.eos_token_id
            output = self.model.generate(input_ids=self.inputs, attention_mask=self.mask,
                                         min_new_tokens=output_tokens, max_new_tokens=output_tokens,
                                         do_sample=False, use_cache=True,
                                         pad_token_id=pad_token_id,
                                         eos_token_id=None, forced_eos_token_id=None)
        self.torch.cuda.synchronize()
        rows = output[:, self.inputs.shape[1]:].detach().cpu().tolist()
        if any(len(row) != output_tokens for row in rows):
            raise ValueError("generation ended before its frozen output token count")
        return {"input_tokens": input_tokens, "generated_tokens": len(rows[0]),
                "batch_size": len(rows), "total_generated_tokens": sum(map(len, rows)),
                "output_token_ids": rows[0], "output_token_ids_by_batch": rows,
                "output_text": self.tokenizer.decode(rows[0], skip_special_tokens=False)}

    def save_checkpoint(self, destination, step):
        destination.mkdir(parents=True, exist_ok=True)
        # PeftModel.save_pretrained writes adapter tensors/config only.  Base
        # weights remain in the separately hashed read-only model cache.
        summary = parameter_summary(self.model.named_parameters(), require_lora=True,
                                    checkpoint_max_bytes=self.config["checkpoint_max_bytes"])
        if any(destination.iterdir()):
            raise ValueError("refusing to overwrite a nonempty checkpoint directory")
        self.model.save_pretrained(str(destination), safe_serialization=True, save_embedding_layers=False)
        checkpoint = destination / "training-state.pt"
        temporary = checkpoint.with_suffix(".pt.tmp")
        self.torch.save({"step": step, "optimizer": self.optimizer.state_dict(), "config": self.config,
                         "base_model_assets": self.identity["assets"], "parameter_summary": summary,
                         "torch_rng_state": self.torch.get_rng_state(),
                         "cuda_rng_state": self.torch.cuda.get_rng_state_all()}, temporary)
        os.replace(temporary, checkpoint)
        files = [{"name": path.name, "bytes": path.stat().st_size, "sha256": _sha256(path)}
                 for path in sorted(destination.iterdir()) if path.is_file()]
        size = sum(row["bytes"] for row in files)
        if size > self.config["checkpoint_max_bytes"]:
            raise ValueError("saved adapter checkpoint exceeds frozen disk budget")
        return {"path": str(destination), "step": step, "bytes": size, "files": files,
                "kind": "peft_adapter_and_adamw_rng_state", "base_weights_included": False}


class WorkerApplication:
    def __init__(self, config, output, engine):
        self.config = validate_config(config)
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.engine = engine
        self.lock = threading.RLock()
        self.engine_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.train_thread = None
        self.checkpoint_saved = False
        self.state = {"schema_version": 1, "role": self.config["role"], "id": self.config["id"],
                      "protocol_id": self.config["protocol_id"], "config_sha256": _json_digest(self.config),
                      "phase": "loading", "ready": False, "step": 0, "completed_requests": 0,
                      "error_count": 0, "last_progress_monotonic_ns": 0,
                      "started_at": utc_now(), "started_monotonic_ns": time.monotonic_ns(),
                      "input_kind": "synthetic_tokenizer_ids", "pid": os.getpid(),
                      "expected_runtime": self.config["expected_runtime"],
                      "policy_environment": {key: os.environ.get(key) for key in _POLICY_ENV}}
        self._persist()

    def _persist(self):
        with self.lock:
            temporary = self.output / "state.json.tmp"
            temporary.write_text(json.dumps(self.state, sort_keys=True, indent=2, allow_nan=False) + "\n")
            os.replace(temporary, self.output / "state.json")

    def _append(self, name, row):
        with (self.output / name).open("a") as stream:
            stream.write(json.dumps(row, sort_keys=True, allow_nan=False) + "\n")
            stream.flush()

    def snapshot(self):
        with self.lock:
            value = json.loads(json.dumps(self.state))
        value.update(observed_at=utc_now(), observed_monotonic_ns=time.monotonic_ns())
        if self.config["expected_runtime"]:
            value["runtime_stats"] = _runtime_stats()
        return value

    def start(self):
        identity = self.engine.describe()
        if identity.get("actual_cuda_uuid", "").lower() != self.config["target_cuda_uuid"].lower():
            raise ValueError("actual CUDA driver UUID differs from target")
        if identity.get("device_count") != 1 or type(identity.get("reported_sm_count")) is not int or identity["reported_sm_count"] < 1:
            raise ValueError("invalid actual CUDA device count or reported SM count")
        if self.config["expected_runtime"]:
            evidence = identity.get("runtime_evidence") or {}
            device = evidence.get("device_info") or {}
            if not evidence.get("loaded") or device.get("pid") != os.getpid():
                raise ValueError("KETRIS shim must be mapped and publish this process's device identity")
            if device.get("actual_cuda_uuid", "").lower() != identity["actual_cuda_uuid"].lower():
                raise ValueError("KETRIS runtime CUDA identity differs from driver")
            if device.get("cuda_error") != 0 or device.get("sm_error") != 0:
                raise ValueError("KETRIS runtime identity observation failed")
            expected = self.config.get("expected_runtime_sha256")
            if expected and not all(row.get("sha256") == expected for row in evidence.get("mapped_libraries", [])):
                raise ValueError("mapped KETRIS shim hash differs from frozen config")
        with self.lock:
            self.state.update(identity)
            self.state.update(phase="ready", ready=True, ready_at=utc_now())
            self._persist()
        if self.config["role"] == "train":
            self.train_thread = threading.Thread(target=self._train, name="gpu-training", daemon=False)
            self.train_thread.start()

    def _fail(self, error):
        with self.lock:
            self.state.update(phase="failed", ready=False, error=str(error), traceback=traceback.format_exc())
            self.state["error_count"] += 1
            self._persist()

    def _save_checkpoint(self):
        if self.config["role"] == "train" and not self.checkpoint_saved:
            destination = Path(self.config["checkpoint_dir"])
            self.state["checkpoint"] = self.engine.save_checkpoint(destination, self.state["step"])
            self.checkpoint_saved = True

    def _train(self):
        try:
            with self.lock:
                self.state.update(phase="training")
                self._persist()
            while not self.stop_event.is_set() and self.state["step"] < self.config["max_steps"]:
                started = time.monotonic_ns()
                with self.engine_lock:
                    row = self.engine.train_step()
                loss = row.get("loss")
                if isinstance(loss, bool) or not isinstance(loss, (int, float)) or not math.isfinite(loss):
                    raise ValueError("training step returned nonfinite loss")
                finished = time.monotonic_ns()
                with self.lock:
                    step = self.state["step"] + 1
                    row.update(step=step, at=utc_now(), started_monotonic_ns=started,
                               finished_monotonic_ns=finished, elapsed_ms=(finished-started)/1e6)
                    self._append("train-steps.jsonl", row)
                    self.state.update(step=step, last_loss=loss, last_progress_monotonic_ns=finished)
                    self._persist()
            reason = "max_steps" if self.state["step"] >= self.config["max_steps"] else self.state.get("stop_reason", "stop")
            with self.engine_lock:
                self._save_checkpoint()
            with self.lock:
                self.state.update(phase="completed" if reason == "max_steps" else "stopped",
                                  ready=False, finish_reason=reason, finished_at=utc_now())
                self._persist()
        except Exception as exc:
            self._fail(exc)

    def generate(self, payload):
        if self.config["role"] != "infer":
            raise ValueError("generate is only supported by inference workers")
        if not isinstance(payload, dict) or not isinstance(payload.get("request_id"), str) or not payload["request_id"]:
            raise ValueError("request_id must be a nonempty string")
        for field in ("input_tokens", "output_tokens"):
            if type(payload.get(field)) is not int or payload[field] != self.config[field]:
                raise ValueError(f"{field} differs from frozen worker config")
        with self.lock:
            if not self.state["ready"] or self.stop_event.is_set():
                raise RuntimeError("worker is not ready")
        started = time.monotonic_ns()
        row = {"request_id": payload["request_id"], "at": utc_now(), "started_monotonic_ns": started,
               "input_kind": "synthetic_tokenizer_ids"}
        try:
            with self.engine_lock:
                if self.stop_event.is_set():
                    raise RuntimeError("worker is stopping")
                generated = self.engine.generate(payload["input_tokens"], payload["output_tokens"])
            if generated.get("generated_tokens") != self.config["output_tokens"] or len(generated.get("output_token_ids", [])) != self.config["output_tokens"]:
                raise ValueError("actual generated token count differs from frozen output count")
            if generated.get("input_tokens") != self.config["input_tokens"] or generated.get("batch_size") != self.config["batch_size"]:
                raise ValueError("actual input token count or batch size differs from frozen workload")
            finished = time.monotonic_ns()
            row.update(generated, finished_monotonic_ns=finished, latency_ms=(finished-started)/1e6, ok=True)
            with self.lock:
                self._append("responses.jsonl", row)
                self.state["completed_requests"] += 1
                self.state["last_progress_monotonic_ns"] = finished
                self._persist()
            return row
        except Exception as exc:
            row.update(ok=False, error=str(exc), finished_monotonic_ns=time.monotonic_ns())
            with self.lock:
                self.state["error_count"] += 1
                self._append("responses.jsonl", row)
                self._persist()
            raise

    def stop(self, reason="signal"):
        with self.lock:
            self.state["stop_reason"] = reason
            self.stop_event.set()
        if self.train_thread and self.train_thread is not threading.current_thread():
            self.train_thread.join()
        if self.config["role"] == "infer":
            with self.engine_lock, self.lock:
                self.state.update(phase="stopped", ready=False, finish_reason=reason, finished_at=utc_now())
                self._persist()


def build_server(application, address):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, body):
            data = json.dumps(body, sort_keys=True, allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            if self.path not in ("/health", "/status"):
                return self.reply(404, {"error": "unknown endpoint"})
            status = application.snapshot()
            return self.reply(200 if self.path == "/status" or status["ready"] else 503, status)

        def do_POST(self):
            if self.path != "/generate":
                return self.reply(404, {"error": "unknown endpoint"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise ValueError("JSON body length must be 1..4096 bytes")
                payload = json.loads(self.rfile.read(length))
                result = application.generate(payload)
                return self.reply(200, result)
            except (ValueError, TypeError) as exc:
                return self.reply(400, {"error": str(exc)})
            except Exception as exc:
                return self.reply(503, {"error": str(exc)})

    server = ThreadingHTTPServer(address, Handler)
    server.daemon_threads = True
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("train", "infer"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--describe", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = validate_config(json.loads(args.config.read_text()))
        if config["role"] != args.role:
            raise ValueError("CLI role differs from config role")
        if args.describe:
            print(json.dumps({**config, "input_kind": "synthetic_tokenizer_ids",
                              "total_parameters": None, "trainable_parameters": None,
                              "parameter_counts_status": "not_observed_model_not_loaded",
                              "execution": "describe_only_no_cuda_execution"}, indent=2, sort_keys=True))
            return 0
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    application = None
    server = None
    try:
        engine = TorchEngine(config)
        application = WorkerApplication(config, args.output, engine)
        application.start()
        server = build_server(application, ("0.0.0.0", config["listen_port"]))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def on_signal(number, _frame):
            with application.lock:
                application.state["stop_reason"] = signal.Signals(number).name
            application.stop_event.set()
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        while not application.stop_event.wait(0.2):
            if application.snapshot()["phase"] in ("completed", "failed"):
                break
        application.stop(application.state.get("stop_reason", "lifecycle_complete"))
        return 1 if application.snapshot()["phase"] == "failed" else 0
    except Exception as exc:
        args.output.mkdir(parents=True, exist_ok=True)
        if application:
            application._fail(exc)
        else:
            (args.output / "startup-error.json").write_text(json.dumps({"error": str(exc),
                "traceback": traceback.format_exc(), "at": utc_now(), "config_sha256": _json_digest(config)}) + "\n")
        print(f"GPU worker failed: {exc}", flush=True)
        return 1
    finally:
        if server:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
