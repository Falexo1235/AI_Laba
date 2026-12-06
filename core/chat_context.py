"""Persist a checkpoint of old chat messages independently of per-run compaction."""
import hashlib
import json

from core.gateway import estimate

RECENT = 12
MESSAGE_LIMIT = 5000
SUMMARY_LIMIT = 3200
CODE_WRITES = {"write_source", "patch_source", "write_file", "edit_file"}


def fingerprint(message):
    return hashlib.sha256(json.dumps(message, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def compact_chat(store, chat, messages, model, event):
    key = "chat-summary-" + chat
    checkpoint = store.get(key, {})
    count = checkpoint.get("count", 0)
    summary = checkpoint.get("summary", "")
    if not 0 < count <= len(messages) or checkpoint.get("anchor") != fingerprint(messages[count - 1]):
        count, summary = 0, ""
    tail_budget = max(1200, model.context // 4)
    keep = len(messages) - count
    while keep > RECENT or keep > 2 and estimate(messages[len(messages) - keep:]) > tail_budget:
        keep -= 1
    stop = len(messages) - keep
    changed = False
    while count < stop:
        end = min(stop, count + 6)
        while end > count + 1 and estimate(messages[count:end]) > model.context // 3:
            end -= 1
        chunk = [{"role": item["role"], "content": item["content"][:MESSAGE_LIMIT]} for item in messages[count:end]]
        payload = [{"role": "assistant", "content": summary}, *chunk] if summary else chunk
        while estimate(payload) > model.context - 1600:
            payload = [item | {"content": item["content"][: len(item["content"]) // 2]}
                       for item in payload]
        result = model.compact(payload)["message"].get("content") or ""
        if not result.strip():
            # A reasoning-only response may have empty content. Keep a recoverable record of prior facts.
            excerpt = "\n".join(item["role"] + ": " + item["content"][:400] for item in chunk)
            result = (summary[:1800] + "\n" + excerpt).strip()
        summary = result.strip()[:SUMMARY_LIMIT]
        count = end
        store.put(key, {"summary": summary, "count": count, "anchor": fingerprint(messages[count - 1])})
        changed = True
    if changed:
        event(f"Сводка старых сообщений сохранена · {count} сообщений")
    return messages[count:], summary


def load_work_checkpoint(store, chat, workspace, game):
    scope = {"workspace": str(workspace), "game": game}
    previous = store.get("work-checkpoint-" + chat, {})
    if all(previous.get(key) == value for key, value in scope.items()):
        return previous
    return scope


def record_work_result(checkpoint, name, args, reply):
    data = reply.get("result", {})
    if name in {"build_bepinex", "build_player_marker"}:
        if data.get("retry"):
            return False
        checkpoint["build"] = {
            "name": data.get("name") or args.get("name"), "compiled": bool(data.get("compiled")),
            "packaged": bool(data.get("packaged")),
            "diagnostics": (data.get("diagnostics") or reply.get("error") or "")[:1800],
        }
        if data.get("source"):
            checkpoint["changed_sources"] = [data["source"]]
        if data.get("target"):
            checkpoint["verified_target"] = data["target"]
        checkpoint.pop("archive", None)
    elif reply.get("ok") and name == "decompile_type" and data.get("saved_path"):
        saved = {"path": data["saved_path"], "assembly": data.get("assembly", args.get("assembly")),
                 "type": args.get("type_name")}
        recent = [item for item in checkpoint.get("decompiled", []) if item["path"] != saved["path"]]
        checkpoint["decompiled"] = (recent + [saved])[-4:]
    elif reply.get("ok") and name in CODE_WRITES and not data.get("retry"):
        path = data.get("path") or args.get("path", "")
        if not path.lower().endswith(".cs"):
            return False
        recent = [item for item in checkpoint.get("changed_sources", []) if item != path]
        checkpoint["changed_sources"] = (recent + [path])[-4:]
        if "build" in checkpoint:
            checkpoint["build"]["sources_changed"] = True
        checkpoint.pop("archive", None)
    else:
        return False
    return True
