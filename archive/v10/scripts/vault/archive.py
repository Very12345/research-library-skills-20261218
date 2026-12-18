"""归档包、安全恢复演练与交付完整性验证。"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from . import core

ARCHIVE_DEFAULT_MAX_MEMBERS = 10000
ARCHIVE_DEFAULT_MAX_UNCOMPRESSED = 512 * 1024 * 1024


def _zip_time(mtime_ns: int) -> tuple[int, int, int, int, int, int]:
    try:
        import time
        t = time.gmtime(max(0, mtime_ns // 1_000_000_000))
        year = max(1980, t.tm_year)
        return (year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec)
    except Exception:
        return (1980, 1, 1, 0, 0, 0)


def _safe_member(name: str) -> bool:
    if not name or "\x00" in name or name.startswith(("/", "\\")) or "\\" in name or ":" in name.split("/")[0]:
        return False
    parts = PurePosixPath(name).parts
    return bool(parts) and all(p not in ("", ".", "..") for p in parts) and not name.endswith("/")


def build_archive(out: Path, policy: dict[str, Any], case_id: str) -> dict[str, Any]:
    files = core.read_jsonl(out / "manifests" / "files.jsonl")
    entries = core.read_jsonl(out / "manifests" / "entries.jsonl")
    file_by_rel = {f["library_relpath"]: f for f in files if f.get("library_relpath") and (out / Path(*f["library_relpath"].split("/"))).is_file()}
    canonical_mode: dict[str, str] = {}
    for e in entries:
        if e.get("is_canonical_source"):
            canonical_mode[e["doc_id"]] = e.get("mode") or "0o644"
    members: list[dict[str, Any]] = []
    payloads: dict[str, tuple[bytes, int, int]] = {}

    def add_real(path: Path, arcname: str, kind: str, meta: dict[str, Any] | None = None) -> None:
        data = path.read_bytes()
        st = os.stat(path)
        payloads[arcname] = (data, st.st_mtime_ns, stat.S_IMODE(st.st_mode))
        rec = {"path": arcname, "sha256": core.sha256_bytes(data), "size": len(data), "kind": kind, **(meta or {})}
        members.append(rec)

    for rel, f in sorted(file_by_rel.items()):
        path = out / Path(*rel.split("/"))
        meta = {
            "doc_id": f["doc_id"], "library_relpath": rel, "source_relpath": f["canonical_source"],
            "access_scope": f.get("access_scope") or policy.get("access_scope") or "未指定",
            "retention": f.get("retention") or core.retention_for(policy, f.get("category_dir") or ""),
            "mode": canonical_mode.get(f["doc_id"], "0o644"), "mode_origin": "source_mode_recorded_not_changed",
        }
        add_real(path, rel, "library", meta)
    for path in sorted((out / "manifests").glob("*")):
        if path.is_file() and not path.is_symlink():
            add_real(path, "manifests/" + path.name, "manifest", {"access_scope": "与工单授权范围一致；来自交付清单"})
    for name in ("qa_results.json", "search_results.json"):
        p = out / name
        if p.is_file() and not p.is_symlink():
            add_real(p, name, "qa", {"access_scope": "与工单授权范围一致；仅含索引证据与引用"})
    readme = (
        "# 科研资料归档包\n\n"
        "本归档由 research-vault-steward 生成，包含实际落库文件与可复核清单。\n"
        f"- case_id: {case_id}\n"
        f"- access_scope: {policy.get('access_scope', '未指定')}\n"
        f"- retention: {core.retention_for(policy, '__default__') if isinstance(policy.get('retention'), dict) else policy.get('retention', '未指定')}\n"
        "- 权限：沿用来源记录；归档解包不自动提升权限。\n"
        "- 恢复：先校验归档 SHA-256，再安全解包到空目录并逐成员回读；不要直接覆盖现有资料库。\n"
    ).encode("utf-8")
    payloads["ARCHIVE_README.md"] = (readme, int(core.now_utc().replace("-", "").replace(":", "").replace("T", "").replace("Z", "")) if False else 0, 0o644)
    members.append({"path": "ARCHIVE_README.md", "sha256": core.sha256_bytes(readme), "size": len(readme), "kind": "readme", "access_scope": "与工单授权范围一致", "retention": policy.get("retention") if isinstance(policy.get("retention"), str) else "见清单"})

    archive_dir = out / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    zip_path = archive_dir / "library_archive.zip"
    tmp_zip = archive_dir / ".library_archive.zip.tmp"
    members_sorted = sorted(members, key=lambda x: x["path"])
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rec in members_sorted:
            data, mtime_ns, mode = payloads[rec["path"]]
            info = zipfile.ZipInfo(rec["path"], date_time=_zip_time(mtime_ns))
            info.create_system = 3
            info.external_attr = ((mode & 0o777) | stat.S_IFREG) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
    os.replace(tmp_zip, zip_path)
    archive_sha, archive_size = core.sha256_file(zip_path)
    manifest = {
        "schema": 1,
        "case_id": case_id,
        "generated_at": core.now_utc(),
        "format": "zip",
        "archive": "archive/library_archive.zip",
        "archive_sha256": archive_sha,
        "archive_size": archive_size,
        "member_count": len(members_sorted),
        "access_scope": policy.get("access_scope") or "未指定",
        "retention_policy": policy.get("retention") or "未指定；由资料责任人确认",
        "permissions_note": "记录来源模式位，不修改源权限；恢复时不继承 setuid/setgid，不自动执行任何成员",
        "entries": members_sorted,
    }
    core.dump_json(archive_dir / "archive_manifest.json", manifest)
    (archive_dir / "library_archive.zip.sha256").write_text(f"{archive_sha}  library_archive.zip\n", encoding="utf-8", newline="\n")
    return manifest


def restore_archive(
    archive_path: Path,
    target_dir: Path,
    manifest_path: Path | None = None,
    report_path: Path | None = None,
    *,
    max_members: int = ARCHIVE_DEFAULT_MAX_MEMBERS,
    max_uncompressed: int = ARCHIVE_DEFAULT_MAX_UNCOMPRESSED,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema": 1, "status": "failed", "archive": str(archive_path), "target": str(target_dir),
        "generated_at": core.now_utc(), "archive_sha256": None, "manifest_checked": False,
        "member_count": 0, "verified_members": 0, "members": [], "errors": [],
    }
    def finish() -> dict[str, Any]:
        if report_path:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            core.dump_json(report_path, report)
        return report
    try:
        if not archive_path.is_file() or archive_path.is_symlink():
            report["errors"].append("归档不存在、不是普通文件或是符号链接")
            return finish()
        archive_sha, archive_size = core.sha256_file(archive_path)
        report["archive_sha256"] = archive_sha
        sidecar = archive_path.with_name(archive_path.name + ".sha256")
        if sidecar.is_file():
            token = sidecar.read_text(encoding="utf-8").split()[0].strip().lower() if sidecar.read_text(encoding="utf-8").strip() else ""
            if token and token != archive_sha:
                report["errors"].append("归档 SHA-256 与 .sha256 侧车不符")
        manifest: dict[str, Any] | None = None
        if manifest_path and manifest_path.is_file():
            manifest = core.read_json(manifest_path)
            report["manifest_checked"] = True
            if manifest.get("archive_sha256") and manifest["archive_sha256"] != archive_sha:
                report["errors"].append("归档 SHA-256 与 archive_manifest.json 不符")
            if manifest.get("archive_size") is not None and int(manifest["archive_size"]) != archive_size:
                report["errors"].append("归档大小与 archive_manifest.json 不符")
        if report["errors"]:
            return finish()
        expected = {e["path"]: e for e in (manifest or {}).get("entries", [])} if manifest else {}
        if target_dir.exists():
            if target_dir.is_symlink() or not target_dir.is_dir():
                report["errors"].append("恢复目标不是普通目录")
                return finish()
            if any(target_dir.iterdir()):
                report["errors"].append("恢复目标非空；为安全不覆盖既有文件，请给出新目录")
                return finish()
        target_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive_path) as zf:
            infos = zf.infolist()
            report["member_count"] = len(infos)
            if len(infos) > max_members:
                report["errors"].append("归档成员数超过安全上限")
                return finish()
            total_declared = sum(i.file_size for i in infos)
            if total_declared > max_uncompressed:
                report["errors"].append("归档解压总大小超过安全上限")
                return finish()
            seen: set[str] = set()
            for info in infos:
                name = info.filename
                if not _safe_member(name):
                    report["errors"].append(f"拒绝不安全成员名：{name!r}")
                    continue
                if name in seen:
                    report["errors"].append(f"拒绝重复成员：{name}")
                    continue
                seen.add(name)
                if stat.S_ISLNK((info.external_attr >> 16) & 0o170000):
                    report["errors"].append(f"拒绝符号链接成员：{name}")
                    continue
                if manifest is not None and name not in expected:
                    report["errors"].append(f"归档含清单未登记成员：{name}")
                    continue
                if manifest is not None and info.file_size != int(expected[name].get("size", -1)):
                    report["errors"].append(f"成员大小与清单不符：{name}")
                    continue
                dest = target_dir.joinpath(*PurePosixPath(name).parts)
                # 防御已存在路径中的符号链接。
                cur = target_dir
                bad_link = False
                for part in PurePosixPath(name).parts:
                    cur = cur / part
                    if cur.is_symlink():
                        bad_link = True
                        break
                if bad_link:
                    report["errors"].append(f"恢复目标路径含符号链接：{name}")
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                h = __import__("hashlib").sha256()
                written = 0
                with zf.open(info, "r") as src, open(dest, "wb") as dst:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)
                        h.update(chunk)
                        written += len(chunk)
                        if written > max_uncompressed:
                            raise core.StewardError("解压写入超过安全上限")
                    dst.flush()
                    os.fsync(dst.fileno())
                digest = h.hexdigest()
                # 写后独立回读，而不是只看写入时哈希。
                readback, readback_size = core.sha256_file(dest)
                exp_sha = expected.get(name, {}).get("sha256") if manifest is not None else None
                ok = readback == digest == (exp_sha if exp_sha is not None else digest) and readback_size == written
                report["members"].append({"path": name, "sha256": digest, "readback_sha256": readback, "size": written, "expected_sha256": exp_sha, "ok": ok})
                if not ok:
                    report["errors"].append(f"成员回读/清单哈希不符：{name}")
                    dest.unlink(missing_ok=True)
                else:
                    report["verified_members"] += 1
            if manifest is not None:
                for name in expected:
                    if name not in seen:
                        report["errors"].append(f"归档缺失清单成员：{name}")
        if not report["errors"] and report["verified_members"] == len(infos):
            report["status"] = "verified"
    except (OSError, zipfile.BadZipFile, core.StewardError, ValueError, RuntimeError) as exc:
        report["errors"].append(f"{type(exc).__name__}: {str(exc)[:200]}")
    return finish()


def enrich_archive(
    result: dict[str, Any],
    inp: Path,
    out: Path,
    policy: dict[str, Any],
    operations: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    manifest = build_archive(out, policy, result["case_id"])
    recovery_dir = out / "recovery"
    restored = recovery_dir / "restored"
    if restored.exists():
        core.safe_rmtree_under(out, restored)
    report_path = recovery_dir / "recovery_report.json"
    report = restore_archive(
        out / "archive" / "library_archive.zip",
        restored,
        out / "archive" / "archive_manifest.json",
        report_path,
        max_members=int(policy.get("archive_max_members") or ARCHIVE_DEFAULT_MAX_MEMBERS),
        max_uncompressed=int(policy.get("archive_max_uncompressed") or ARCHIVE_DEFAULT_MAX_UNCOMPRESSED),
    )
    result["archive"] = {
        "path": "archive/library_archive.zip",
        "manifest_path": "archive/archive_manifest.json",
        "sha256_path": "archive/library_archive.zip.sha256",
        "sha256": manifest["archive_sha256"],
        "size": manifest["archive_size"],
        "member_count": manifest["member_count"],
        "verified_members": report["verified_members"],
        "recovery_status": report["status"],
    }
    result["recovery_drill"] = {"report_path": "recovery/recovery_report.json", "status": report["status"], "target": "recovery/restored", "verified_members": report["verified_members"]}
    result["summary"]["archive_members"] = manifest["member_count"]
    result["summary"]["restore_verified_members"] = report["verified_members"]
    result["summary"]["restore_status"] = report["status"]
    for a in ("archive/library_archive.zip", "archive/archive_manifest.json", "archive/library_archive.zip.sha256", "recovery/recovery_report.json"):
        if a not in result["artifacts"]:
            result["artifacts"].append(a)
    if report["status"] != "verified":
        msg = "归档恢复演练未通过：" + "；".join(report["errors"][:3])
        issues.append({"code": "archive_restore_failed", "path": "recovery/recovery_report.json", "severity": "blocking", "message": msg})
        warnings.append(msg)
        if result["status"] == "complete":
            result["status"] = "partial"
        core.add_operation(operations, "archive_restore_drill", "recovery/restored", "failed", errors=len(report["errors"]))
    else:
        core.add_operation(operations, "archive_restore_drill", "recovery/restored", "verified", members=report["verified_members"], archive_sha256=manifest["archive_sha256"])
    result.setdefault("capabilities_added", []).append(f"归档恢复演练：ZIP 含 {manifest['member_count']} 个成员，解包到新目录后回读 {report['verified_members']} 个成员，状态 {report['status']}")
    return result


def enrich_verify(result: dict[str, Any], out: Path, operations: list[dict[str, Any]]) -> dict[str, Any]:
    """生成阶段的预检；最终交付哈希在写完 result/report 后由 verify_output 复核。"""
    checked = 0
    mismatches: list[dict[str, Any]] = []
    for f in result.get("documents", []):
        rel = f.get("library_relpath")
        if not rel:
            continue
        p = out / Path(*rel.split("/"))
        if not p.is_file() or p.is_symlink():
            mismatches.append({"path": rel, "issue": "missing_or_symlink"})
            continue
        digest, size = core.sha256_file(p)
        checked += 1
        if digest != f.get("sha256") or size != f.get("size"):
            mismatches.append({"path": rel, "issue": "hash_or_size_mismatch"})
    ok = not mismatches
    pre = {"schema": 1, "ok": ok, "generated_at": core.now_utc(), "checked_library_files": checked, "mismatches": mismatches, "scope": "生成阶段的落库文件预检；完整交付清单校验请运行 verify 并读取 verification_report.json"}
    core.dump_json(out / "manifests" / "preflight_verification.json", pre)
    result["verification_precheck"] = {"ok": ok, "checked": checked, "mismatches": mismatches, "report": "manifests/preflight_verification.json"}
    result.setdefault("checks", []).append({"name": "delivery_hash_precheck", "ok": ok, "detail": f"生成阶段重新回读 {checked} 个落库文件；最终交付清单由 verify 独立复核"})
    if "manifests/preflight_verification.json" not in result["artifacts"]:
        result["artifacts"].append("manifests/preflight_verification.json")
    if not ok:
        result["status"] = "partial"
        result.setdefault("issues", []).append({"code": "library_hash_mismatch", "path": "library/", "severity": "blocking", "message": "生成阶段预检发现落库文件缺失或哈希不符"})
    core.add_operation(operations, "preflight_verify", "library/", "ok" if ok else "mismatch", checked=checked)
    return result


def verify_output(out: Path, report_path: Path | None = None) -> dict[str, Any]:
    dpath = out / "deliverables.json"
    report: dict[str, Any] = {"schema": 1, "ok": False, "generated_at": core.now_utc(), "output": str(out), "checked": 0, "missing": [], "tampered": [], "unlisted": [], "symlinks": [], "errors": []}
    if not dpath.is_file():
        report["errors"].append("deliverables.json 不存在")
    else:
        try:
            d = core.read_json(dpath)
            listed = set()
            for row in d.get("files", []):
                rel = row["path"]
                listed.add(rel)
                path = out.joinpath(*PurePosixPath(rel).parts)
                if path.is_symlink():
                    report["symlinks"].append(rel)
                    continue
                if not path.is_file():
                    report["missing"].append(rel)
                    continue
                try:
                    digest, size = core.sha256_file(path)
                except OSError as exc:
                    report["errors"].append(f"读取失败 {rel}: {type(exc).__name__}")
                    continue
                report["checked"] += 1
                if digest != row.get("sha256") or size != row.get("size"):
                    report["tampered"].append({"path": rel, "expected_sha256": row.get("sha256"), "actual_sha256": digest, "expected_size": row.get("size"), "actual_size": size})
            for path in sorted(out.rglob("*")):
                if path.is_file() or path.is_symlink():
                    rel = path.relative_to(out).as_posix()
                    if rel in ("deliverables.json", "verification_report.json", "repair_log.json", "handoff_acceptance.json", "handoff.md") or rel.startswith(".staging/"):
                        continue
                    if rel not in listed:
                        report["unlisted"].append(rel)
            report["ok"] = not (report["missing"] or report["tampered"] or report["unlisted"] or report["symlinks"] or report["errors"])
        except Exception as exc:
            report["errors"].append(f"校验过程失败：{type(exc).__name__}: {exc}")
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        core.dump_json(report_path, report)
    return report


def repair_output(out: Path, archive_path: Path, manifest_path: Path | None, report_path: Path | None = None) -> dict[str, Any]:
    import tempfile
    report: dict[str, Any] = {"schema": 1, "generated_at": core.now_utc(), "status": "failed", "output": str(out), "archive": str(archive_path), "repaired": [], "verified_library_files": 0, "errors": []}
    tmp_root = Path(tempfile.mkdtemp(prefix="steward-repair-"))
    try:
        if not manifest_path or not manifest_path.is_file():
            manifest_path = archive_path.with_name("archive_manifest.json")
        if not manifest_path.is_file():
            report["errors"].append("缺少归档清单，无法确认应恢复的成员")
            return report
        manifest = core.read_json(manifest_path)
        restored = tmp_root / "restored"
        rr = restore_archive(archive_path, restored, manifest_path, tmp_root / "restore_report.json")
        if rr["status"] != "verified":
            report["errors"].extend(rr["errors"] or ["归档恢复校验未通过"])
            return report
        entries = {e["path"]: e for e in manifest.get("entries", []) if e.get("kind") == "library"}
        lib_root = out / "library"
        all_ok = True
        for rel, ent in sorted(entries.items()):
            src = restored / Path(*rel.split("/"))
            dest = out / Path(*rel.split("/"))
            exp = ent["sha256"]
            before = None
            if dest.is_symlink():
                report["errors"].append(f"落库路径是符号链接，拒绝修复：{rel}")
                all_ok = False
                continue
            if dest.is_file():
                before, _ = core.sha256_file(dest)
            if before == exp:
                report["verified_library_files"] += 1
                continue
            if not src.is_file() or core.sha256_file(src)[0] != exp:
                report["errors"].append(f"归档临时恢复成员不可用：{rel}")
                all_ok = False
                continue
            # 确保落库路径各层不是符号链接。
            cur = out
            unsafe = False
            for part in Path(rel).parts:
                cur = cur / part
                if cur.is_symlink():
                    unsafe = True
                    break
            if unsafe:
                report["errors"].append(f"落库路径含符号链接，拒绝修复：{rel}")
                all_ok = False
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".repair.tmp")
            data = src.read_bytes()
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, dest)
            after, after_size = core.sha256_file(dest)
            if after != exp or after_size != ent["size"]:
                report["errors"].append(f"替换后回读不符：{rel}")
                all_ok = False
                continue
            report["repaired"].append({"path": rel, "before_sha256": before, "expected_sha256": exp, "after_sha256": after, "action": "restored_from_verified_archive"})
            report["verified_library_files"] += 1
        report["status"] = "repaired" if (all_ok and report["repaired"]) else ("no_action" if all_ok else "failed")
    except Exception as exc:
        report["errors"].append(f"{type(exc).__name__}: {str(exc)[:200]}")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        core.dump_json(report_path, report)
    return report
