"""Live target SSH connector — extract and check DTB from a running board.

Workflow
────────
1. SSH into *target* (``user@host[:port]``).
2. Read ``/sys/firmware/fdt`` from the running kernel (binary DTB).
3. Transfer the binary to a local temp file.
4. Decompile DTB → DTS with ``socc.fdt``; no ``dtc`` is needed.
5. Parse the DTS and return a ``SoC`` model (+ the temp DTS path).

Requirements
────────────
- OpenSSH client (``ssh``) on the local host.
- The remote target must allow SSH and read access to ``/sys/firmware/fdt``.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Tuple

from socc.model import SoC


# ──────────────────────────────────────────────────────────────────────────────


def _validate_host(host: str) -> str:
    """Reject hosts that could be interpreted as ssh options.

    A user-supplied target beginning with ``-`` (e.g. ``-oProxyCommand=...``)
    would otherwise be parsed as an option by ssh, allowing local command
    execution.
    """
    if not host or host.startswith("-"):
        raise ValueError(
            f"Invalid SSH target {host!r}: must be 'user@host' or "
            "'user@host:port' and may not start with '-'."
        )
    return host


def _ssh_args(target: str, port: Optional[int]) -> list:
    """Build base ssh argument list (no StrictHostKeyChecking for dev boards).

    Ends with ``--`` so the host argument appended by callers can never be
    parsed as an ssh option.
    """
    args = ["ssh", "-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=10"]
    if port:
        args += ["-p", str(port)]
    args.append("--")
    return args


def _parse_target(target: str) -> Tuple[str, Optional[int]]:
    """Parse ``user@host`` or ``user@host:port`` → (host_str, port_or_None).

    Returns the full ``user@host`` string as *host_str* for use in ssh.
    """
    # strip trailing slash just in case
    target = target.rstrip("/")
    if ":" in target.split("@")[-1]:
        at = target.rsplit(":", 1)
        host = at[0]
        try:
            port = int(at[1])
        except ValueError:
            host = target
            port = None
    else:
        host = target
        port = None
    return host, port


def extract_live_dts(
    target: str,
    soc_name: str = "auto",
    timeout: int = 30,
) -> Tuple[SoC, str]:
    """Connect to *target* via SSH, extract the live FDT, and return a SoC model.

    Args:
        target:   ``user@host`` or ``user@host:port``
        soc_name: SoC identifier or ``"auto"`` to take it from the root ``compatible``.
        timeout:  SSH operation timeout in seconds.

    Returns:
        ``(SoC_model, local_dts_path)`` — the model and the temp DTS file path.
        The temp file is in ``/tmp/`` and persists until the next ``socc``
        invocation or manual deletion.

    Raises:
        RuntimeError: if the SSH connection fails or returns no device tree.
    """
    from socc.fdt import FdtError, dtb_to_dts
    from socc.parser import parse_dts_file
    from socc.commands._shared import detect_soc_from_model

    host, port = _parse_target(target)
    _validate_host(host)

    # ── Step 1: extract raw DTB from running kernel ────────────────────────
    dtb_tmp = tempfile.NamedTemporaryFile(
        suffix=".dtb", prefix="socc_live_", delete=False
    )
    dtb_path = dtb_tmp.name
    dtb_tmp.close()

    ssh_base = _ssh_args(host, port)

    # Use `dd` to read the FDT blob — more portable than cat for binary files
    extract_cmd = ssh_base + [host, "dd if=/sys/firmware/fdt bs=4096 2>/dev/null"]
    try:
        with open(dtb_path, "wb") as fout:
            result = subprocess.run(
                extract_cmd,
                stdout=fout,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
        if result.returncode != 0:
            raise RuntimeError(
                f"SSH command failed (exit {result.returncode}).  "
                f"Stderr: {result.stderr.decode(errors='replace').strip()}"
            )
        dtb_size = Path(dtb_path).stat().st_size
        if dtb_size < 64:
            raise RuntimeError(
                f"Extracted FDT is too small ({dtb_size} bytes). "
                "Check that /sys/firmware/fdt is accessible on the target "
                f"(try: ssh {host} ls -la /sys/firmware/fdt)."
            )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"SSH connection to '{host}' timed out after {timeout}s.")
    except FileNotFoundError:
        raise RuntimeError(
            "OpenSSH client not found on this host.  "
            "Install it with:  brew install openssh  (macOS) or "
            "apt-get install openssh-client  (Debian/Ubuntu)."
        )

    # ── Step 2: decompile DTB → DTS ───────────────────────────────────────
    dts_path = str(Path(dtb_path).with_suffix(".dts"))
    try:
        text = dtb_to_dts(Path(dtb_path).read_bytes())
    except FdtError as exc:
        raise RuntimeError(f"Cannot read the device tree of {host}: {exc}") from None
    Path(dts_path).write_text(text, encoding="utf-8")

    # ── Step 3: parse DTS and build SoC model ─────────────────────────────
    model = parse_dts_file(dts_path, "unknown" if soc_name == "auto" else soc_name)
    if soc_name == "auto":
        # From the root compatible; the model string ("Radxa ROCK 5B") has no SoC name
        model.name = detect_soc_from_model(model)
    return model, dts_path


__all__ = ["extract_live_dts"]
