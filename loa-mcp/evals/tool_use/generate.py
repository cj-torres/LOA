"""Container worker. Read chat turns from stdin, write raw model text to stdout."""

import json
from pathlib import Path
import sys


def isolation():
    status = Path("/proc/self/status").read_text().splitlines()
    capabilities = int(next(row.split()[1] for row in status if row.startswith("CapEff:")), 16)
    interfaces = [row.split(":")[0].strip() for row in Path("/proc/net/dev").read_text().splitlines()[2:]]
    if capabilities or set(interfaces) - {"lo"} or any(Path(path).exists() for path in ("/home", "/run", "/sys", "/dev/nvidia0")):
        raise RuntimeError("unexpected capabilities, network interface, device or host mount")
    return {"capabilities": capabilities, "interfaces": interfaces, "host_home_and_run_absent": True}


def main():
    boundary = isolation()
    import torch
    from transformers import AutoConfig, AutoModelForCausalLM, AutoTokenizer

    threads, limit = map(int, sys.argv[1:3])
    torch.set_num_threads(threads)
    torch.set_num_interop_threads(1)
    local = {"local_files_only": True, "trust_remote_code": False}
    tokenizer = AutoTokenizer.from_pretrained("/model", **local)
    if not tokenizer.chat_template and Path("/model/chat_template.json").exists():
        tokenizer.chat_template = json.loads(Path("/model/chat_template.json").read_text())["chat_template"]
    if not tokenizer.chat_template:
        raise ValueError("model must supply a native chat template")
    config = AutoConfig.from_pretrained("/model", **local)
    example = tokenizer.apply_chat_template(
        [{"role": "user", "content": "Hello"}], tokenize=False,
        tools=[{"type": "function", "function": {"name": "fixture_probe", "parameters": {"type": "object"}}}],
        add_generation_prompt=True,
    )
    if "fixture_probe" not in example:
        raise ValueError("native template omitted the offered tool")
    if config.model_type == "qwen3_vl":
        from transformers import Qwen3VLForConditionalGeneration
        model_class = Qwen3VLForConditionalGeneration
    elif config.model_type == "qwen3" and "Qwen3ForCausalLM" in (config.architectures or []):
        model_class = AutoModelForCausalLM
    else:
        raise ValueError(f"expected a generative Qwen checkpoint, got {config.architectures!r}")
    if "--probe" in sys.argv:
        print(json.dumps(dict(boundary, model_type=config.model_type, template_includes_tools=True)))
        return
    model = model_class.from_pretrained(
        "/model", **local, use_safetensors=True, dtype=torch.float32,
    ).eval()
    if "--int8" in sys.argv:
        from torch.ao.quantization import quantize_dynamic
        if "fbgemm" not in torch.backends.quantized.supported_engines:
            raise ValueError("the int8 option requires a PyTorch build with FBGEMM")
        torch.backends.quantized.engine = "fbgemm"
        quantize_dynamic(model, {torch.nn.Linear}, dtype=torch.qint8, inplace=True)
    eos = model.generation_config.eos_token_id
    stop_ids = set(eos if isinstance(eos, list) else [eos])
    with torch.inference_mode():
        for line in sys.stdin:
            try:
                request = json.loads(line)
                prompt = tokenizer.apply_chat_template(
                    request["messages"], tools=request["tools"], tokenize=False,
                    add_generation_prompt=True, enable_thinking=False,
                )
                encoded = tokenizer(prompt, return_tensors="pt", add_special_tokens=False)
                length = encoded.input_ids.shape[1]
                if length > 8192:
                    raise ValueError(f"input has {length} tokens, evaluation limit is 8192")
                sequence = model.generate(
                    input_ids=encoded.input_ids, attention_mask=encoded.attention_mask,
                    max_new_tokens=limit, do_sample=False, num_beams=1,
                )[0, length:].tolist()
                count = len(sequence)
                stopped = bool(sequence and sequence[-1] in stop_ids)
                if stopped:
                    sequence.pop()
                response = {
                    "text": tokenizer.decode(sequence, skip_special_tokens=False),
                    "prompt_tokens": length, "completion_tokens": count,
                    "finish_reason": "stop" if stopped else "length",
                }
            except (KeyError, TypeError, ValueError, RuntimeError) as exc:
                response = {"error": f"{type(exc).__name__}: {exc}"}
            print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
