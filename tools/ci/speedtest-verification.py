#!/usr/bin/env python3
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path


def official_step(name):
    import yaml

    replacements = {
        "matrix.name": "${FIRC_TARGET}",
        "matrix.config": "config/entware/${FIRC_TARGET}.config",
        "steps.entware_feed.outputs.artifacts_dir": "${FIRC_ARTIFACTS}",
        "steps.toolchain.outputs.entware_config": "${FIRC_TARGET%_kn}",
    }
    workflow = yaml.safe_load(Path(".github/workflows/build.yml").read_text())
    script, = (
        step["run"] for step in workflow["jobs"]["build"]["steps"] if step.get("name") == name
    )
    print(re.sub(r"\$\{\{\s*(.*?)\s*\}\}", lambda m: replacements[m[1]], script))


def capture_hook(path):
    source = path.read_text()
    marker = "$(eval $(call BuildPackage,firc))"
    if source.count(marker) != 1:
        raise ValueError(f"Could not locate BuildPackage in {path}")
    # Capture before the SDK strips the staged ELF or removes the build tree.
    hook = """define FircAudit/KeepUnstripped
\tcp "$(PKG_BUILD_DIR)/src/backend-c/build/entware-$(FIRC_TARGET)/fircd" /artifacts/fircd.unstripped
endef
Hooks/Compile/Post += FircAudit/KeepUnstripped

"""
    path.write_text(source.replace(marker, hook + marker))


def ipk_member(path, name):
    with path.open("rb") as raw:
        is_ar = raw.read(8) == b"!<arch>\n"
    if is_ar:
        return subprocess.check_output(["ar", "p", path, name])
    with tarfile.open(path, "r:*") as archive:
        member, = (m for m in archive.getmembers() if m.name.removeprefix("./") == name)
        return archive.extractfile(member).read()


def frontend_deps(directory):
    packages = {}
    for manifest in directory.rglob("package.json"):
        parent = manifest.parent.parent
        if parent.name.startswith("@"):
            parent = parent.parent
        if parent.name == "node_modules":
            package = json.loads(manifest.read_text())
            packages[manifest.relative_to(directory).as_posix()] = package["version"]
    if not packages:
        raise ValueError(f"No frontend dependencies under {directory}")
    print(json.dumps(packages, indent=2, sort_keys=True))


def elf_info(binary, directory, label):
    sections = subprocess.check_output(["readelf", "-SW", binary], text=True)
    dynamic = subprocess.check_output(["readelf", "-dW", binary], text=True)
    programs = subprocess.check_output(["readelf", "-lW", binary], text=True)
    (directory / (label + ".readelf.txt")).write_text(sections + "\n" + dynamic + "\n" + programs)
    sizes = {
        name: int(size, 16)
        for name, size in re.findall(
            r"^\s*\[\s*\d+\]\s+(\.text|\.data|\.bss|\.symtab)\s+\S+\s+\S+\s+\S+\s+([a-fA-F0-9]+)\b",
            sections,
            re.MULTILINE,
        )
    }
    interpreter = re.search(r"Requesting program interpreter: ([^\]]+)", programs)
    deps = {"PT_INTERP": [interpreter[1]] if interpreter else []}
    for kind in ("NEEDED", "RPATH", "RUNPATH"):
        deps[kind] = sorted(re.findall(r"\(" + kind + r"\)[^\n]*?\[([^\]]+)\]", dynamic))
    return sizes, deps


def measure(directory):
    package = directory / "firc.ipk"
    full = directory / "fircd.unstripped"
    binaries = {}
    with tarfile.open(fileobj=io.BytesIO(ipk_member(package, "data.tar.gz")), mode="r:gz") as payload:
        webui = 0
        installed = 0
        for member in payload.getmembers():
            name = member.name.removeprefix("./")
            if member.isfile():
                installed += member.size
            if member.isfile() and name.startswith("opt/usr/share/firc/skins/default/"):
                webui += member.size
            if name in {"opt/bin/fircd", "opt/bin/tunvless"} and member.isfile():
                binary = directory / (Path(name).name + ".packaged")
                binary.write_bytes(payload.extractfile(member).read())
                binaries[Path(name).name] = binary
    if not webui:
        raise ValueError(f"{package}: WebUI payload missing")

    with tarfile.open(fileobj=io.BytesIO(ipk_member(package, "control.tar.gz")), mode="r:gz") as control:
        member, = (m for m in control.getmembers() if m.name.removeprefix("./") == "control")
        metadata = control.extractfile(member).read().decode()
    (directory / "control.txt").write_text(metadata)
    pkg_deps = re.search(r"^Depends:\s*(.+)$", metadata, re.MULTILINE)
    if not pkg_deps:
        raise ValueError(f"{package}: no Depends field")

    full_sections, _ = elf_info(full, directory, "fircd.unstripped")
    if ".symtab" not in full_sections:
        raise ValueError(f"{full}: symbol table absent")
    stripped_sections, fircd_deps = elf_info(binaries["fircd"], directory, "fircd.packaged")
    if ".symtab" in stripped_sections:
        raise ValueError(f"{binaries['fircd']}: symbol table still present")
    _, tunvless_deps = elf_info(binaries["tunvless"], directory, "tunvless.packaged")

    metrics = {
        "Entware .ipk (compressed)": package.stat().st_size,
        "Installed files (data.tar.gz uncompressed)": installed,
        "tunvless packaged by SDK": binaries["tunvless"].stat().st_size,
        "fircd before SDK stripping": full.stat().st_size,
        "fircd packaged by SDK": binaries["fircd"].stat().st_size,
        "WebUI file payload (uncompressed)": webui,
    }
    for label, sections in (("unstripped", full_sections), ("packaged", stripped_sections)):
        for name in (".text", ".data", ".bss"):
            metrics[f"fircd {label} {name}"] = sections.get(name)
    deps = {
        "Package Depends": sorted(dep.strip() for dep in pkg_deps[1].split(",")),
        "fircd": fircd_deps,
        "tunvless": tunvless_deps,
    }
    return metrics, deps


def compare(directory):
    base, candidate = directory / "base", directory / "candidate"
    for name in ("node.txt", "frontend-deps.json"):
        if (base / name).read_text() != (candidate / name).read_text():
            raise ValueError(f"Build environments differ: {name}")
    before, base_deps = measure(base)
    after, candidate_deps = measure(candidate)
    before["Frontend dist (uncompressed)"] = int((base / "frontend-dist.bytes").read_text())
    after["Frontend dist (uncompressed)"] = int((candidate / "frontend-dist.bytes").read_text())
    print("| Metric | Base, bytes | Candidate, bytes | Delta, bytes | Delta, % |")
    print("|---|---:|---:|---:|---:|")
    for key, a in before.items():
        b = after[key]
        delta = f"{b-a:+d}" if a is not None and b is not None else "—"
        percent = f"{(b-a)/a*100:+.3f}%" if a and b is not None else "—"
        print(f"| {key} | {a if a is not None else '—'} | {b if b is not None else '—'} | {delta} | {percent} |")
    print("\n## Runtime dependencies\n")
    for label, deps in (("Base", base_deps), ("Candidate", candidate_deps)):
        print(f"{label}\n")
        print(chr(96) * 3 + "json")
        print(json.dumps(deps, indent=2))
        print(chr(96) * 3)
        print()
    print(f"Runtime dependency change: {'yes' if base_deps != candidate_deps else 'none'}")
    print("\nA dash in a section size means the SDK stripped section headers or omitted that section.")


if __name__ == "__main__":
    mode, value = sys.argv[1:]
    if mode == "official-step":
        official_step(value)
    elif mode == "capture-hook":
        capture_hook(Path(value))
    elif mode == "frontend-deps":
        frontend_deps(Path(value))
    elif mode == "compare":
        compare(Path(value))
    else:
        raise SystemExit(f"Unknown mode: {mode}")
