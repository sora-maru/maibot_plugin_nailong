"""从独立仓库的干净 HEAD 构建并回读校验插件安装包。"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_GIT = Path("C:/Program Files/Git/cmd/git.exe")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--git", default=str(WINDOWS_GIT) if WINDOWS_GIT.is_file() else shutil.which("git") or "git")
    args = parser.parse_args()

    def git(*params: str) -> bytes:
        return subprocess.check_output([args.git, "-C", str(ROOT), *params])

    if Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve() != ROOT:
        raise SystemExit("请在插件独立仓库中打包。")
    if git("status", "--porcelain", "--untracked-files=all"):
        raise SystemExit("工作区不干净，请先提交或移除本地变更。")
    commit = git("rev-parse", "HEAD").decode().strip()
    names = git("ls-tree", "-rz", "--name-only", commit).decode().rstrip("\0").split("\0")
    files = {name: git("show", f"{commit}:{name}") for name in names}
    manifest = json.loads(files["_manifest.json"])
    version = manifest["version"]
    if manifest["id"] != "github.sora-maru.nailong" or not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
        raise ValueError("清单标识或版本号不合法")
    if not {"plugin.py", "config.py", "webui.json", "webui/index.html", "nailong_core/__init__.py"} <= files.keys():
        raise ValueError("插件入口或管理页文件缺失")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"maibot_plugin_nailong-{version}.zip"
    prefix = "maibot_plugin_nailong/"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(files.items()):
            archive.writestr(prefix + name, content)
    with zipfile.ZipFile(target) as archive:
        if archive.testzip() is not None or archive.namelist() != [prefix + name for name in sorted(files)]:
            raise RuntimeError("压缩包校验或文件清单不一致。")
        if json.loads(archive.read(prefix + "_manifest.json")) != manifest:
            raise RuntimeError("清单内容不一致")
        for name, content in files.items():
            if archive.read(prefix + name) != content:
                raise RuntimeError(f"文件内容不一致：{name}")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix(".zip.sha256").write_text(f"{digest}  {target.name}\n", encoding="ascii")
    print(json.dumps({"archive": str(target), "files": len(files), "sha256": digest, "commit": commit}, indent=2))


if __name__ == "__main__":
    main()
