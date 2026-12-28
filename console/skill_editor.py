"""在用户技能目录新建技能或按版本编辑 Markdown 正文。"""

import os
import re
import tempfile
from pathlib import Path

import yaml

if __package__:
    from .skill_store import FILE_LIMIT, SkillError, _name, _read, _safe_io, _snapshot
else:
    from skill_store import FILE_LIMIT, SkillError, _name, _read, _safe_io, _snapshot


_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
_HEADER = re.compile(rb"\A(?:\xef\xbb\xbf)?---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.S)
_CONFLICT = "技能已被修改，请重新载入后再编辑。"


def _line(value, label, limit):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit or not value.isprintable():
        raise SkillError(f"{label}请填写 1 到 {limit} 个字符的单行文本。")
    return value.strip()


def _body(value):
    if not isinstance(value, str) or not value.strip():
        raise SkillError("请输入技能的 Markdown 正文。")
    text = value.replace("\r\n", "\n")
    if _CONTROL.search(text):
        raise SkillError("技能正文含无效字符。")
    if len(text.encode("utf-8")) > 256 * 1024:
        raise SkillError("技能正文不能超过 256 KiB。")
    return text.strip("\n")


def _yaml(data):
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=2048)


@_safe_io
def create_skill(store, skill_id: str, title: str, description: str, body: str) -> dict:
    if not isinstance(skill_id, str) or len(skill_id) > 64 or not _ID.fullmatch(skill_id):
        raise SkillError("技能标识限 1 到 64 个小写英文字母或数字，可用单个短横线分隔。")
    title = _line(title, "技能名称", 64)
    description = _line(description, "技能说明", 1024)
    if "<" in description or ">" in description or description.startswith("[TODO:"):
        raise SkillError("请移除说明中的尖括号或模板占位文本。")
    body = _body(body)
    target = store._local / skill_id
    if os.path.lexists(target):
        raise SkillError("技能标识已被占用，请换一个标识。")

    meta = _yaml({"name": skill_id, "description": description})
    interface = {
        "display_name": title,
        "short_description": description if len(description) <= 64 else description[:63] + "…",
        "default_prompt": f"请使用 ${skill_id} 协助我完成「{title}」任务。",
    }
    # 暂存目录与目标位于同一个文件系统。全部写好才公开，失败时不留半成品。
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".creating-") as tmp:
        stage = Path(tmp)
        (stage / "agents").mkdir(mode=0o700)
        (stage / "agents/openai.yaml").write_text(_yaml({"interface": interface}), encoding="utf-8")
        (stage / "SKILL.md").write_text(f"---\n{meta}---\n\n{body}\n", encoding="utf-8")
        if os.path.lexists(target):
            raise SkillError("技能标识已被占用，请刷新列表。")
        stage.rename(target)
    return {"id": skill_id}


def _install_entry(folder, fd, pending, previous, tree, content):
    # 在移走入口前确认文件系统支持独占安装和回滚需要的硬链接。
    probe = pending.with_name("probe")
    os.link(pending, probe, follow_symlinks=False)
    probe.unlink()
    staged = pending.stat()
    if not os.path.samestat(folder.lstat(), os.fstat(fd)):
        raise SkillError(_CONFLICT)
    # 扫描附件期间其他编辑器可能已经换掉入口。先移走实际入口，再核对即将替换的内容。
    os.replace("SKILL.md", previous, src_dir_fd=fd)
    try:
        raw, info = _read(None, previous, FILE_LIMIT)
        if (raw != tree.data["SKILL.md"] or (info.st_mode & 0o777) != tree.modes["SKILL.md"]
                or not os.path.samestat(folder.lstat(), os.fstat(fd))):
            raise SkillError(_CONFLICT)
        # 目标路径若被另一位写入者占用，link 会失败，不会覆盖它。
        os.link(pending, "SKILL.md", dst_dir_fd=fd, follow_symlinks=False)
    except BaseException:
        try:
            os.link(previous, "SKILL.md", dst_dir_fd=fd, follow_symlinks=False)
        except OSError:
            raise SkillError(f"无法还原入口，已保留 skills/{previous.parent.name}/previous，请人工核对。") from None
        previous.unlink()
        raise
    # 释放暂存硬链接后，按原目录句柄回读内容，并确认用户当前看到的仍是同一入口。
    pending.unlink()
    try:
        actual, entry = _read(fd, "SKILL.md", FILE_LIMIT)
        if (actual != content or not os.path.samestat(entry, staged)
                or not os.path.samestat((folder / "SKILL.md").lstat(), staged)
                or not os.path.samestat(folder.lstat(), os.fstat(fd))):
            raise SkillError(_CONFLICT)
    except (OSError, SkillError):
        # 外部刚写入的目录和入口保持原样，不用旧版覆盖它。
        (previous.parent / "proposed").write_bytes(content)
        raise SkillError(f"保存时目录或入口已变化，已保留 skills/{previous.parent.name}/"
                         " 中的 previous 和 proposed，请人工核对。") from None
    # 外部程序可能在入口被移走前已打开旧文件，随后才完成写入。
    after = previous.stat()
    if after.st_size != info.st_size or after.st_ctime_ns != info.st_ctime_ns:
        raise SkillError(f"保存时旧入口仍有写入，已保留 skills/{previous.parent.name}/previous，请人工核对。")
    previous.unlink()


@_safe_io
def edit_skill(store, skill_id: str, revision: str, body: str) -> dict:
    body = _body(body)
    folder = store._local / _name(skill_id)
    tree = _snapshot(folder)
    if tree.revision != revision:
        raise SkillError(_CONFLICT)
    raw = tree.data["SKILL.md"]
    header = _HEADER.match(raw)
    if not header:
        raise SkillError("技能文件头不完整，请先在本机修复。")
    try:
        meta = yaml.safe_load(header[1])
        original = raw[header.end():].decode("utf-8")
    except (UnicodeError, ValueError, yaml.YAMLError, RecursionError):
        raise SkillError("技能文件头或编码无效，请先在本机修复。") from None
    if not isinstance(meta, dict) or meta.get("name") != skill_id:
        raise SkillError("技能名与目录不符，请先在本机修复。")
    if body == original.replace("\r\n", "\n").strip("\n"):
        raise SkillError("正文没有变化，无需保存。")

    # 保留已有 YAML 的注释、引号、BOM 及换行格式，不重新序列化用户的元数据。
    newline = "\r\n" if b"\r\n" in header[0] else "\n"
    prefix = header[0] if header[0].endswith(b"\n") else header[0] + newline.encode()
    content = prefix + (newline + body.replace("\n", newline) + newline).encode()
    tree.check_replacement("SKILL.md", content)
    backup = store._save({skill_id: tree}, "auto")

    work = Path(tempfile.mkdtemp(dir=folder.parent, prefix=".editing-"))
    pending, previous = work / "SKILL.md", work / "previous"
    try:
        with pending.open("xb") as output:
            os.fchmod(output.fileno(), tree.modes["SKILL.md"])
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        # 编辑期间外部工具可能更新目录。再次核对整个目录并绑定目标目录句柄。
        fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            if _snapshot(folder).revision != revision:
                raise SkillError(_CONFLICT)
            _install_entry(folder, fd, pending, previous, tree, content)
        finally:
            os.close(fd)
    finally:
        pending.unlink(missing_ok=True)
        if not os.path.lexists(previous):
            work.rmdir()
    return {"id": skill_id, "backup": backup["id"]}
