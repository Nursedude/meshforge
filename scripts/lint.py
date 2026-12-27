#!/usr/bin/env python3
"""
MeshForge Linter - Check for common issues and coding standards.

Checks:
- MF001: Path.home() violations (must use get_real_user_home for sudo compatibility)
- MF002: shell=True in subprocess calls (security risk)
- MF003: Bare except: clauses (should use except Exception:)
- MF004: Missing timeout in subprocess calls
- MF005: (removed — was GLib.idle_add check, GTK4 removed in v0.5.x)
- MF006: safe_import for first-party modules (must use direct imports)
- MF007: Direct TCPInterface creation (must use connection manager, Issue #17)
- MF008: Raw systemctl for service state decisions (must use service_check, Issue #20)
- MF009: RNS.Reticulum() without configdir (causes EADDRINUSE, Issue #12)
- MF010: time.sleep() in daemon loops (must use _stop_event.wait(), H1)
- MF011: Repair logic in _nomadnet_rns_checks.py (must be in _rns_repair.py/diagnostics)
- MF012: Context-loaded doc size in BYTES (CONTEXT_DOC_LIMITS: persistent_issues, ROADMAP, CLAUDE.md, rules/*)
- MF013: Bare sqlite3.connect() outside db_helpers.py (must use connect_tuned)
- MF014: Operator-specific values (hostnames, personal email, /home/<user>/) — break repo portability
- MF016: @patch('src.utils.paths.…') in tests — production imports via bare 'utils.paths', divergent class objects
- MF017: hardened systemd unit (ProtectHome=read-only) ReadWritePaths drift vs the three meshforge buckets (Issue #58)
- MF018: TUI shell-escapes (editor spawns, "run/install manually", "run with sudo") — the In-Domain Principle ratchet (foundations/in_domain_principle.md)
- MF019: RNS.Reticulum() constructed outside the guarded chokepoint (must use open_reticulum() from utils.rns_init; #68/#69, RNS T2-isolate arc)
- MF020: apply_config_and_restart() return (bool, msg) discarded in TUI handlers (hardcoded-success-after-unchecked-action, honest-signal Issues #74-#77)
- MF021: subprocess/systemctl/os.system/Popen/shell=True in the mini-dudeai engine/sources/actions (observation-only invariant — mini observes, never executes)
- MF022: bare/exit-code-masked pip & swallowed apt in shell installers (must route through scripts/lib/install_common.sh — pip-presence + PEP 668 + checked rc; install-hardening arc)
- MF023: blocking meshtastic interface creation (_create_interface — the nodedb sync) in the map collector outside the bounded helper _collect_interface_bounded (serving must never block on collection; 2026-06-23 moc1 spin)
- MF024: version SSOT (src/__version__.py) vs pyproject/README badge+heading drift (the 4-way-drift guard; delegates to scripts/version_consistency_check.py)
- MF025: file-size ratchet — src/ python files over 1,500 lines (frozen 2026-07-13 baseline for the 5 known offenders, which may only shrink; split the file, never raise the cap)
- MF026: config/state torn-write guard — os.O_TRUNC banned + non-atomic config `open("w")` ratcheted vs a frozen baseline (route through utils.paths.atomic_write_text; ported from the client repo's MED3 config-atomicity rule)
- MF027: probe fail-dark guard — in probe_* functions, an except-handler returning None without note_disposition (THE #80 class: degraded state reads as 'all is well' forever; build:fix doctrine 2026-07-29)
- MF030: domain roadmap rules (scripts/roadmap.py — item format, unique IDs, provenance pointers resolve, public text MF014/MF015-clean, docs/roadmap.md current; roadmap cohesion 2026-10-22)
- MF031: exact map position (5+ decimals of a degree) in a tracked file, .claude/ included (scripts/position_check.py, byte-locked in both apps; also run on every branch by private_details.yml)
- MF029: RNode radio MODE changed outside the session chokepoint (CMD_PROMISC / RADIO_STATE written raw; must use utils.rnode_session.rnode_session — a mode outlives the process that set it, and a stranded promiscuous RNode stops receiving; self-inflicted 2026-09-08)
- MF028: state-saver swallow guard — in watchdog `_save_*`/`_write_*`/`_persist_*` helpers, an except-handler that leaves NO witness (no call, no assignment, no non-None return). Ten savers swallowed with a bare `pass` on 2026-09-02; route through probe_core.note_state_write_failure

Usage:
    python3 scripts/lint.py [files...]
    python3 scripts/lint.py --all
    python3 scripts/lint.py --staged
"""

import argparse
import ast
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Tuple, Optional
from dataclasses import dataclass
from enum import Enum


class Severity(Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass
class LintIssue:
    file: str
    line: int
    severity: Severity
    code: str
    message: str

    def __str__(self):
        icon = {"error": "E", "warning": "W", "info": "I"}[self.severity.value]
        return f"{self.file}:{self.line}: [{icon}] {self.code}: {self.message}"


class MeshForgeLinter:
    """Linter for MeshForge-specific coding standards."""

    def __init__(self):
        self.issues: List[LintIssue] = []

    def lint_file(self, filepath: str) -> List[LintIssue]:
        """Lint a single file and return issues found."""
        issues = []

        if not filepath.endswith('.py'):
            return issues

        # Self-skip: the linter source legitimately contains every pattern
        # it detects (in detection regexes, docstrings, allowlist comments).
        # Per-line rules don't have rule-by-rule allowlists for this file,
        # so skip the whole file. MF014 still scans via its own pass.
        if os.path.basename(filepath) == 'lint.py' and 'scripts' in filepath.split(os.sep):
            return issues

        try:
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                lines = f.readlines()
        except (IOError, OSError) as e:
            return [LintIssue(filepath, 0, Severity.ERROR, "MF000", f"Cannot read file: {e}")]

        content = ''.join(lines)

        # Check each line. Track the running char offset of each line so the
        # lookahead/lookback rules (MF001/MF004/MF009/MF010) use THIS line's
        # position, not content.find(line) — which returns the FIRST textual
        # occurrence. Identical line text is common (`time.sleep(1)`,
        # `result = subprocess.run(`), so recomputing by text made a real
        # violation on a later duplicate line resolve its context from an
        # earlier twin — a silent gate miss (2026-07-09 frontier review of
        # the gates themselves).
        offset = 0
        for i, line in enumerate(lines, 1):
            issues.extend(self._check_line(filepath, i, line, content, offset))
            offset += len(line)

        return issues

    def _check_line(self, filepath: str, lineno: int, line: str, content: str,
                    line_offset: int = -1) -> List[LintIssue]:
        """Check a single line for issues."""
        issues = []
        stripped = line.strip()
        # Backward-compatible fallback: callers that don't pass the true
        # offset get the legacy (first-occurrence) behaviour rather than a
        # crash. lint_file always passes the exact offset.
        if line_offset < 0:
            line_offset = content.find(line)

        # Skip comments
        if stripped.startswith('#'):
            return issues

        # MF001: Path.home() violation
        # Skip the paths.py utility file that defines get_real_user_home()
        if 'Path.home()' in line and 'paths.py' not in filepath:
            # Skip string literals (changelog entries, documentation).
            # Recognize f-string prefixes (f", f', rf", rf', fr", fr') as
            # string-literal starts — without this, an f-string assertion
            # message that mentions Path.home() in its display text trips
            # MF001 as a false positive.
            is_string_literal = (
                stripped.startswith('"')
                or stripped.startswith("'")
                or stripped.startswith('f"')
                or stripped.startswith("f'")
                or stripped.startswith('rf"')
                or stripped.startswith("rf'")
                or stripped.startswith('fr"')
                or stripped.startswith("fr'")
            )
            # Acceptable fallback patterns:
            # 1. return Path.home() in a fallback function
            # 2. else Path.home() in a ternary after SUDO_USER check
            # 3. Inside an except ImportError block with SUDO_USER handling nearby
            is_fallback_pattern = (
                'return Path.home()' in line or
                'else Path.home()' in line or
                ('def get_real_user_home' in content and 'Path.home()' in line)
            )
            # Also check if this is in an except block after trying to import paths
            context_start = max(0, line_offset - 500)
            nearby_context = content[context_start:line_offset + len(line)]
            has_import_fallback = (
                'from utils.paths import' in nearby_context and
                'except ImportError' in nearby_context
            )
            if not is_string_literal and not is_fallback_pattern and not has_import_fallback:
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF001",
                    "Use get_real_user_home() instead of Path.home() for sudo compatibility"
                ))

        # MF002: shell=True security risk
        # Only flag actual subprocess calls, not comments/docstrings/patterns
        if 'shell=True' in line and 'subprocess' in content:
            # Must look like actual code: subprocess.run(..., shell=True, ...)
            # Skip if: in docstring, comment, string literal, or pattern definition
            is_actual_call = (
                re.search(r'subprocess\.\w+\s*\([^)]*shell\s*=\s*True', line) or
                (stripped.startswith('subprocess.') and 'shell=True' in line) or
                ('shell=True' in line and '(' in line and ')' in line and 'subprocess' in line)
            )
            # Exclude comments and docstring-like content
            is_doc_or_comment = (
                stripped.startswith('#') or
                stripped.startswith('"""') or
                stripped.startswith("'''") or
                'Security:' in line or  # Common docstring pattern
                'NEVER' in line or      # Documentation
                'pattern' in line.lower() or
                line.strip().startswith('"') or
                line.strip().startswith("'")
            )
            if is_actual_call and not is_doc_or_comment:
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF002",
                    "Avoid shell=True in subprocess calls - use list args instead"
                ))

        # MF003: Bare except clause
        if re.match(r'^\s*except\s*:\s*(#.*)?$', line):
            issues.append(LintIssue(
                filepath, lineno, Severity.WARNING, "MF003",
                "Bare except: clause - use 'except Exception:' at minimum"
            ))

        # MF004: subprocess.run/call/Popen without timeout
        subprocess_pattern = r'subprocess\.(run|call|Popen)\s*\('
        if re.search(subprocess_pattern, line):
            # Skip if marked as interactive or intentionally no timeout
            if '# Interactive' in line or '# no timeout' in line.lower():
                pass  # Skip interactive commands
            # Skip if it's inside a string (changelog, pattern definition)
            elif (stripped.startswith('"') or stripped.startswith("'") or
                  'SECURITY:' in line or 'IMPROVED:' in line or 'pattern' in line.lower()):
                pass  # Skip changelog/documentation/pattern strings
            else:
                # Look ahead for timeout in the same statement
                start_idx = line_offset
                if start_idx != -1:
                    # Get the call text (matching parens)
                    context = content[start_idx:start_idx + 500]
                    paren_count = 0
                    call_text = ""
                    for char in context:
                        call_text += char
                        if char == '(':
                            paren_count += 1
                        elif char == ')':
                            paren_count -= 1
                            if paren_count == 0:
                                break

                    # Check for timeout in call or kwargs unpacking nearby
                    has_timeout = 'timeout' in call_text
                    # Check for **kwargs pattern - look back for kwargs dict with timeout
                    if '**' in call_text:
                        kwargs_match = re.search(r'\*\*(\w+)', call_text)
                        if kwargs_match:
                            kwargs_name = kwargs_match.group(1)
                            # Look back in content for this dict definition with timeout
                            lookback = content[max(0, start_idx - 1000):start_idx]
                            if f"'{kwargs_name}'" in lookback or f'"{kwargs_name}"' in lookback:
                                pass  # Skip - complex case
                            elif f'{kwargs_name}' in lookback and 'timeout' in lookback:
                                has_timeout = True

                    if not has_timeout and 'Popen' not in line:
                        issues.append(LintIssue(
                            filepath, lineno, Severity.WARNING, "MF004",
                            "subprocess call without timeout parameter"
                        ))

        # MF006: safe_import for first-party modules
        # First-party modules must use direct imports, not safe_import
        if 'safe_import(' in line and 'safe_import.py' not in filepath:
            first_party_prefixes = (
                "'utils.", "'commands.", "'gateway.", "'core.",
                "'launcher_tui.", "'config.", "'monitoring.", "'plugins.",
                "'cli.", "'agent.", "'amateur.", "'diagnostics.", "'updates.",
            )
            if any(prefix in line for prefix in first_party_prefixes):
                # Skip docstrings/comments/examples
                if not stripped.startswith('#') and not stripped.startswith('"') and not stripped.startswith("'"):
                    issues.append(LintIssue(
                        filepath, lineno, Severity.ERROR, "MF006",
                        "safe_import used for first-party module - use direct import instead"
                    ))

        # MF005: Removed — was GLib.idle_add check for GTK4 thread safety.
        # GTK4 was removed in v0.5.x; TUI (whiptail/dialog) is the only interface.

        # MF007: Direct TCPInterface creation (bypasses connection manager)
        # meshtasticd supports ONE TCP client — direct creation causes thrashing (Issue #17)
        if 'TCPInterface(' in line:
            # Allowlist: files that ARE the connection infrastructure
            conn_infrastructure = (
                'connection_manager.py', 'meshtastic_connection.py', 'connections.py',
            )
            # Files that use the global lock correctly (tracked, not violations)
            lock_aware_files = (
                'node_monitor.py', 'device_controller.py',
                'mesh_bridge.py',
            )
            basename = os.path.basename(filepath)
            is_infra = any(f in filepath for f in conn_infrastructure)
            is_lock_aware = any(f in filepath for f in lock_aware_files)
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_comment = stripped.startswith('#')
            is_test = '/tests/' in filepath or 'test_' in basename
            if not is_infra and not is_lock_aware and not is_string and not is_comment and not is_test:
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF007",
                    "Direct TCPInterface() creation — use MeshtasticConnection from "
                    "connection_manager.py or acquire MESHTASTIC_CONNECTION_LOCK first (Issue #17)"
                ))

        # MF008: Raw systemctl for service state decisions (bypasses service_check)
        if 'systemctl' in line and 'subprocess' in line:
            basename = os.path.basename(filepath)
            # Only flag state-determining calls, not display-only (status --no-pager)
            is_state_check = (
                "'is-active'" in line or '"is-active"' in line or
                "'restart'" in line or '"restart"' in line or
                "'start'" in line or '"start"' in line or
                "'stop'" in line or '"stop"' in line or
                "'enable'" in line or '"enable"' in line
            )
            is_display_only = '--no-pager' in line or "'status'" in line or '"status"' in line
            is_service_check = 'service_check.py' in filepath
            is_string = stripped.startswith('"') or stripped.startswith("'")
            if is_state_check and not is_display_only and not is_service_check and not is_string:
                issues.append(LintIssue(
                    filepath, lineno, Severity.WARNING, "MF008",
                    "Raw systemctl call — use helpers from utils.service_check instead (Issue #20)"
                ))

        # MF009: RNS.Reticulum() without configdir
        # Without configdir, RNS reads user config with interfaces → EADDRINUSE (Issue #12)
        if 'Reticulum(' in line and 'configdir' not in line:
            basename = os.path.basename(filepath)
            is_test = '/tests/' in filepath or 'test_' in basename
            is_comment = stripped.startswith('#')
            is_string = stripped.startswith('"') or stripped.startswith("'")
            # Only flag actual code calls — pattern: assignment or standalone call
            # e.g. "self._reticulum = RNS.Reticulum(" or "reticulum = RNS.Reticulum("
            is_actual_call = bool(re.search(
                r'=\s*\w*\.?Reticulum\s*\(', line
            ))
            if not is_test and not is_comment and not is_string and is_actual_call:
                # Check if configdir is on the next few lines (multi-line call)
                line_idx = line_offset
                if line_idx != -1:
                    following = content[line_idx:line_idx + 300]
                    if 'configdir' not in following.split(')')[0]:
                        issues.append(LintIssue(
                            filepath, lineno, Severity.ERROR, "MF009",
                            "RNS.Reticulum() without configdir= — will cause EADDRINUSE "
                            "when rnsd is running (Issue #12)"
                        ))

        # MF019: RNS.Reticulum() constructed outside the guarded chokepoint.
        # The RNS T2-isolate arc (sub-arc B+C, 2026-05-29) routes ALL in-process
        # RNS init through utils/rns_init.py::open_reticulum so a wedged rnsd
        # degrades (#68 fail-open) instead of hanging the calling thread, and a
        # foreign @rns owner fails loud (#69). Raw construction elsewhere
        # reintroduces the silent-hang class. Mirror of MF007/TestTCPConnection.
        if 'Reticulum(' in line:
            basename = os.path.basename(filepath)
            is_test = '/tests/' in filepath or 'test_' in basename
            is_comment = stripped.startswith('#')
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_actual_call = bool(
                re.search(r'=\s*\w*\.?Reticulum\s*\(', line)
                or re.search(r'\breturn\s+\w*\.?Reticulum\s*\(', line)
            )
            # Allowlisted homes for an actual RNS.Reticulum() construction:
            #   - utils/rns_init.py — THE chokepoint (open_reticulum + the
            #     watchdog-guarded constructor).
            #   (rns_interfaces.py was allowlisted until 2026-09-28: its
            #   NomadNet probe now runs open_reticulum() in NomadNet's own
            #   interpreter — the exemption covered the #68 hang but not the
            #   #69 squat; TUI audit finding 7.)
            chokepoint_files = (
                'utils/rns_init.py',
            )
            is_allowed = any(f in filepath for f in chokepoint_files)
            if (is_actual_call and not is_test and not is_comment
                    and not is_string and not is_allowed):
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF019",
                    "RNS.Reticulum() constructed outside the guarded chokepoint "
                    "— use open_reticulum() from utils.rns_init (degrades on a "
                    "wedged rnsd instead of hanging the thread; #68/#69). If the "
                    "call is genuinely isolated, add it to the chokepoint "
                    "allowlist in lint.py + TestRNSReticulumChokepoint."
                ))

        # MF029: RNode radio MODE written outside the session chokepoint.
        # Promiscuous mode and radio state are MODES the device stays in — they
        # outlive the process that set them, and RNS's own RNodeInterface init
        # never clears them. On 2026-09-08 link_test_capture set promiscuous on
        # two production RNodes and exited; both stopped receiving normally and
        # stayed that way, which presented as a one-way RF link and cost an
        # afternoon. TCP being up is what hid it — on a pure-RF gateway the same
        # bug is a total outage. Route mode changes through
        # utils.rnode_session.rnode_session, which restores what it set on every
        # exit path. Mirror of MF007 (TCPInterface) and MF019 (RNS.Reticulum).
        if 'CMD_PROMISC' in line or 'CMD_RADIO_STATE' in line:
            basename = os.path.basename(filepath)
            is_test = '/tests/' in filepath or 'test_' in basename
            is_comment = stripped.startswith('#')
            # Allowlisted homes: the chokepoint itself defines and uses these.
            chokepoint_files = ('utils/rnode_session.py',)
            is_allowed = any(f in filepath for f in chokepoint_files)
            # Only flag an actual write to the device, not a constant reference.
            is_write = bool(re.search(r'(write|kiss_cmd|_cmd)\s*\(', line))
            if is_write and not is_test and not is_comment and not is_allowed:
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF029",
                    "RNode radio mode written outside the session chokepoint — "
                    "use rnode_session() from utils.rnode_session. A mode "
                    "outlives the process that set it: a stranded promiscuous "
                    "RNode stops receiving and RNS never clears it "
                    "(self-inflicted 2026-09-08, two production radios)."
                ))

        # MF020: apply_config_and_restart() return value discarded in a TUI handler.
        # The function returns (success, msg) precisely so callers surface a
        # failed daemon restart; a bare-statement call drops it and feeds the
        # #74-#77 "hardcoded success after an unchecked action" defect class (the
        # 2026-06-08 TUI audit found 8 such sites). Honest pattern:
        #   ok, msg = apply_config_and_restart('meshtasticd')
        #   self.ctx.report_action(ok, "Applied", ..., "Restart Failed", msg)
        norm_path = filepath.replace(os.sep, '/')
        if 'launcher_tui/handlers/' in norm_path:
            if re.match(r'^_?apply_config_and_restart\s*\(', stripped):
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF020",
                    "apply_config_and_restart() return (bool, msg) discarded — "
                    "bind 'ok, msg = ...' and surface restart failure via "
                    "ctx.report_action (honest-signal class, Issues #74-#77)"
                ))

        # MF011: _nomadnet_rns_checks.py must not contain repair/service logic
        if '_nomadnet_rns_checks.py' in filepath:
            repair_patterns = ['start_service(', 'stop_service(', 'enable_service(', 'chmod(']
            # subprocess is only flagged for service management commands
            subprocess_forbidden = ['systemctl', 'pkill', 'rnstatus', 'rnsd']
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_comment = stripped.startswith('#')
            is_import = 'import' in line or 'safe_import' in line
            if not is_string and not is_comment and not is_import:
                for pattern in repair_patterns:
                    if pattern in line:
                        issues.append(LintIssue(
                            filepath, lineno, Severity.ERROR, "MF011",
                            f"Repair logic in _nomadnet_rns_checks.py — move to "
                            f"_rns_repair.py or diagnostics handler"
                        ))
                        break
                if 'subprocess' in line:
                    for cmd in subprocess_forbidden:
                        if f"'{cmd}'" in line or f'"{cmd}"' in line:
                            issues.append(LintIssue(
                                filepath, lineno, Severity.ERROR, "MF011",
                                f"Service management subprocess in _nomadnet_rns_checks.py — "
                                f"move to _rns_repair.py or diagnostics handler"
                            ))
                            break

        # MF013: bare sqlite3.connect() must go through utils.db_helpers.connect_tuned
        # — closes the 2026-04-26 fleet wedge class (1.95 GB rollback-journal
        # DB stalled the service 16+ minutes in jbd2_log_wait_commit). The helper
        # itself uses sqlite3.connect (allowed); test fixtures may also.
        if 'sqlite3.connect(' in line:
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_comment = stripped.startswith('#')
            basename = os.path.basename(filepath)
            # db_audit.py is the AUDITOR of what connect_tuned produces. It
            # opens each DB read-only (`file:...?mode=ro`) to read back
            # journal_mode/synchronous/journal_size_limit. Routing it through
            # connect_tuned would make it APPLY the very PRAGMAs it is
            # checking for — a checker consuming the artifact it validates,
            # the 2026-07-25 gen_fleet_hosts class. It must stay raw, and
            # read-only so it cannot mutate what it measures.
            # sqlite_snapshot.py (fleet_backup, 2026-12-14) is the same shape:
            # a read-only (`mode=ro`) backup-API READER of the live store, and
            # stdlib-only because fleet_backup runs before any install exists.
            allowlisted_files = {'db_helpers.py', 'db_audit.py', 'sqlite_snapshot.py'}
            in_tests = '/tests/' in filepath or basename.startswith('test_')
            if (not is_string and not is_comment and basename not in allowlisted_files
                    and not in_tests):
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF013",
                    "Bare sqlite3.connect() — use utils.db_helpers.connect_tuned "
                    "(WAL + sync=NORMAL + 64MB journal cap)"
                ))

        # MF016: @patch('src.utils.paths.…') silently no-ops because production
        # code imports via `from utils.paths import …` and conftest puts only
        # `src/` on sys.path — `src.utils.paths` and `utils.paths` resolve to
        # different module objects with different ReticulumPaths class objects.
        # The patch lands on src.utils.paths.ReticulumPaths; the consumer uses
        # utils.paths.ReticulumPaths; the mock never fires. The test then
        # passes-by-coincidence on a fleet box where the real method returns
        # the expected value (see project_ci_red_2026_05_03_cascade.md).
        # Cure: patch at the consumer's namespace OR use bare 'utils.paths.…'.
        basename_lc = os.path.basename(filepath)
        if (basename_lc.startswith('test_') or '/tests/' in filepath) and '@patch' in line:
            if re.search(r"@patch\(\s*['\"]src\.utils\.paths\.", line):
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF016",
                    "@patch('src.utils.paths.…') silently no-ops — production "
                    "imports via 'from utils.paths import …' (different module "
                    "object). Use 'utils.paths.…' or patch at the consumer's "
                    "namespace (Issue: 2026-05-03 CI cascade)"
                ))

        # MF010: time.sleep() in daemon loops (should use _stop_event.wait())
        if 'time.sleep(' in line:
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_comment = stripped.startswith('#')
            if not is_string and not is_comment:
                # Check if we're inside a daemon loop method
                func_match = content.rfind('def ', 0, line_offset)
                if func_match != -1:
                    func_sig = content[func_match:func_match + 200].split('\n')[0]
                    daemon_patterns = ('_loop', '_run', 'run_forever', '_poll', '_monitor')
                    if any(p in func_sig for p in daemon_patterns):
                        issues.append(LintIssue(
                            filepath, lineno, Severity.WARNING, "MF010",
                            "time.sleep() in daemon loop — use _stop_event.wait() for clean shutdown"
                        ))

        return issues

    def lint_files(self, files: List[str]) -> List[LintIssue]:
        """Lint multiple files."""
        all_issues = []
        for f in files:
            if os.path.isfile(f):
                all_issues.extend(self.lint_file(f))
        return all_issues


class StagedListError(RuntimeError):
    """git could not produce the staged list. NEVER mapped to [] — an empty
    list reads as "nothing staged" and the gate passes clean (honest_failure_
    modes #1; Fable r3 I1: one non-UTF-8 name blanked the whole list)."""


def _staged_names() -> List[str]:
    """Staged paths exactly as git names them: -z (NUL-separated, never
    quoted), raw bytes → os.fsdecode (a non-UTF-8 name survives as surrogate
    escapes and still opens). ACMRT: added/copied/modified/renamed/typechanged
    — every status that leaves a file to lint."""
    try:
        result = subprocess.run(
            ['git', 'diff', '--cached', '--name-only', '-z', '--diff-filter=ACMRT'],
            capture_output=True,
            timeout=10
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise StagedListError(f"git diff --cached could not run: {e}") from e
    if result.returncode != 0:
        err = os.fsdecode(result.stderr).strip()[:200]
        raise StagedListError(f"git diff --cached exited {result.returncode}: {err}")
    return [os.fsdecode(n) for n in result.stdout.split(b'\0') if n]


def get_staged_files() -> List[str]:
    """Staged Python files. Raises StagedListError when git can't say."""
    return [f for f in _staged_names() if f.endswith('.py')]


def get_staged_files_all_types() -> List[str]:
    """Staged text-like files (any extension MF014 scans). Raises StagedListError."""
    return [f for f in _staged_names()
            if os.path.splitext(f)[1].lower() in MF014_SCAN_EXTENSIONS]


# MF014: Operator-specific value blocklist.
# Catches hardcoded fleet-specific values that break repo portability for new
# users. Drove the 2026-04-26 source scrub (commit 155a74d) and Path B history
# rewrite. These values must NEVER land in source, templates, scripts, or root
# docs. Allowed in: this file (defines them), the regression test that asserts
# them, and the .claude/ subtree (operator-private context, intentionally
# non-portable per project_repo_portability_scrub.md).
MF014_PATTERNS = [
    # generic (2026-12-02): no operator's literal address in a public repo
    (re.compile(r'[A-Za-z0-9._%+-]+@(?:gmail|googlemail|yahoo|hotmail|outlook|live|icloud|aol|proton|protonmail)\.(?:com|me)\b', re.I),
     "personal email — use noreply form 177804819+Nursedude@users.noreply.github.com"),
    (re.compile(r'wh6gxz\s+nurse\s+dude', re.IGNORECASE),
     "old git author 'wh6gxz nurse dude' — use Nursedude"),
    (re.compile(r'\bnursedude@meshforge\b', re.IGNORECASE),
     "placeholder email 'nursedude@meshforge' — use noreply form"),
    (re.compile(r'\bvolcanoai\b', re.IGNORECASE),
     "fleet hostname 'volcanoai' — use placeholder or read from config"),
    (re.compile(r'\bmeshforge-moc[0-9]?\b', re.IGNORECASE),
     "fleet hostname 'meshforge-moc*' — use placeholder or read from config"),
    (re.compile(r'\bhawaiinet\b', re.IGNORECASE),
     "regional name 'hawaiinet' — use 'regional' placeholder"),
    (re.compile(r'\bf68c2f56cb61527b6c9ad603b9a5009a\b'),
     "specific LXMF gateway hash — use placeholder"),
    (re.compile(r'/home/wh6gxz/'),
     "user-specific home path — use /home/<user>/ or get_real_user_home()"),
]

MF014_ALLOWED_FILES = {
    'scripts/lint.py',
    'tests/test_regression_guards.py',
    # Lint's own tests need literal violating vectors to pin the rule.
    'tests/test_lint_mf014_local_patterns.py',
    # The Prometheus scrape config legitimately points at real fleet
    # hosts — that's what a scrape config IS. Future templating
    # refactor (placeholders + install-time substitution) would let
    # this come back under MF014; until then, allowlist.
    'templates/prometheus/prometheus.yml',
}

MF014_ALLOWED_DIRS = {
    '.claude',  # operator-private context, non-portable by design
}

# Path prefixes (multi-segment) that are exempt from MF014. Substack posts
# are dated narrative artifacts where the operator's box names are the
# protagonists — sanitizing them damages the published story. MF015 still
# governs LAN-IP leaks in the same tree.
MF014_ALLOWED_PREFIXES = (
    'docs/substack' + os.sep,
)

MF014_SCAN_EXTENSIONS = {
    '.py', '.sh', '.bash', '.yaml', '.yml', '.json', '.toml', '.ini', '.cfg',
    '.conf', '.service', '.md', '.txt', '.rst', '.html', '.js', '.css', '.tmpl',
    '.example', '.j2',
}

MF014_SCAN_EXCLUDE_DIRS = {
    '.git', 'venv', '.venv', '__pycache__', 'node_modules', '.pytest_cache',
    '.tox', '.cache', '.mypy_cache', '.ruff_cache', 'dist', 'build', '.eggs',
}


# MF014 local operator patterns. The operator's own subnets/IPs are themselves
# operator-specific, so they can never be listed in this (public) file — doing
# so would BE the leak (found 2026-07-23: a real LAN IP landed in a docstring
# and the tracked patterns above were structurally blind to it). Extra
# deny-patterns load from an UNTRACKED per-box file instead:
#
#   ~/.config/meshforge/lint_operator_patterns.txt   (override with
#   MESHFORGE_LINT_LOCAL_PATTERNS=<path>)
#
# Format: one entry per line — <regex><TAB or 2+ spaces><message>. A regex
# that itself contains a run of 2+ spaces MUST use a tab separator (a tab, when
# present, always wins; the 2-spaces split is only the tabless fallback).
# Blank lines and '#' comments skipped. Absence of the file is normal (CI
# never carries it; the operator boxes' pre-commit/pre-push hooks are the leak
# gate). An unreadable file or a bad regex is LOUD (stderr) — a silently
# dropped pattern set would read as "no leaks" (honest_failure_modes #1).
MF014_LOCAL_PATTERNS_ENV = 'MESHFORGE_LINT_LOCAL_PATTERNS'
MF014_LOCAL_PATTERNS_DEFAULT = os.path.join(
    '~', '.config', 'meshforge', 'lint_operator_patterns.txt')


def _real_user_home() -> str:
    """The invoking user's home, sudo-aware — MF001 in miniature.

    Under sudo, expanduser('~') is /root, so the operator's deny-patterns
    file silently vanished and the leak gate was OFF with no witness.
    (utils.paths.get_real_user_home is the codebase SSOT, but lint.py stays
    import-free of src/ — this replicates its SUDO_USER resolution inline.)
    """
    sudo_user = os.environ.get('SUDO_USER', '')
    if (sudo_user and sudo_user != 'root'
            and '/' not in sudo_user and '..' not in sudo_user
            and os.geteuid() == 0):
        try:
            import pwd
            return pwd.getpwnam(sudo_user).pw_dir
        except (KeyError, ImportError, OSError):
            pass
    return os.path.expanduser('~')


def load_local_operator_patterns(path: str = None) -> List[tuple]:
    """Load operator-local MF014 patterns; [] when the file is absent."""
    if path is None:
        path = os.environ.get(MF014_LOCAL_PATTERNS_ENV) or MF014_LOCAL_PATTERNS_DEFAULT
    if path == '~' or path.startswith(('~/', '~' + os.sep)):
        path = os.path.join(_real_user_home(), path[2:] if len(path) > 1 else '')
    else:
        path = os.path.expanduser(path)
    if not os.path.exists(path):
        return []
    patterns: List[tuple] = []
    try:
        with open(path, 'r', encoding='utf-8') as f:
            for lineno, raw in enumerate(f, 1):
                line = raw.strip()
                if not line or line.startswith('#'):
                    continue
                # Tab wins when present so a regex containing 2+ literal
                # spaces survives; the 2-spaces split is the tabless fallback.
                if '\t' in line:
                    parts = re.split(r'\t+', line, maxsplit=1)
                else:
                    parts = re.split(r' {2,}', line, maxsplit=1)
                regex = parts[0].strip()
                message = (parts[1].strip() if len(parts) > 1
                           else 'operator-local pattern (no message)')
                try:
                    patterns.append((re.compile(regex), message))
                except re.error as e:
                    print(f"lint: WARNING: bad regex in {path}:{lineno}: {e}",
                          file=sys.stderr)
    except (IOError, OSError) as e:
        print(f"lint: WARNING: local operator patterns unreadable ({path}): {e}",
              file=sys.stderr)
    return patterns


_MF014_LOCAL_PATTERNS = load_local_operator_patterns()


def _check_operator_values_in_file(filepath: str, rel_path: str) -> List[LintIssue]:
    issues: List[LintIssue] = []
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            for lineno, line in enumerate(f, 1):
                for pattern, message in MF014_PATTERNS:
                    if pattern.search(line):
                        issues.append(LintIssue(
                            rel_path, lineno, Severity.ERROR, "MF014", message,
                        ))
                        break  # one violation per line is enough
                else:
                    for pattern, message in _MF014_LOCAL_PATTERNS:
                        if pattern.search(line):
                            issues.append(LintIssue(
                                rel_path, lineno, Severity.ERROR, "MF014", message,
                            ))
                            break
    except (IOError, OSError):
        pass
    return issues


def check_operator_values_in_files(files: List[str], repo_root: str = '.') -> List[LintIssue]:
    """MF014: scan a specific set of files (e.g. staged) for operator values."""
    issues: List[LintIssue] = []
    for f in files:
        rel_path = os.path.relpath(f, repo_root) if os.path.isabs(f) else f
        first_seg = rel_path.split(os.sep)[0]
        if first_seg in MF014_ALLOWED_DIRS:
            continue
        if any(rel_path.startswith(p) for p in MF014_ALLOWED_PREFIXES):
            continue
        if rel_path in MF014_ALLOWED_FILES:
            continue
        ext = os.path.splitext(rel_path)[1].lower()
        if ext not in MF014_SCAN_EXTENSIONS:
            continue
        if not os.path.isfile(f):
            continue
        issues.extend(_check_operator_values_in_file(f, rel_path))
    return issues


def check_operator_values_full_tree(repo_root: str = '.') -> List[LintIssue]:
    """MF014: scan the whole repo tree for operator values."""
    issues: List[LintIssue] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in MF014_SCAN_EXCLUDE_DIRS]
        rel_root = os.path.relpath(root, repo_root)
        first_seg = rel_root.split(os.sep)[0] if rel_root != '.' else ''
        if first_seg in MF014_ALLOWED_DIRS:
            dirs[:] = []
            continue
        for filename in files:
            rel_path = os.path.normpath(os.path.join(rel_root, filename)) if rel_root != '.' else filename
            if any(rel_path.startswith(p) for p in MF014_ALLOWED_PREFIXES):
                continue
            if rel_path in MF014_ALLOWED_FILES:
                continue
            ext = os.path.splitext(filename)[1].lower()
            if ext not in MF014_SCAN_EXTENSIONS:
                continue
            filepath = os.path.join(root, filename)
            issues.extend(_check_operator_values_in_file(filepath, rel_path))
    return issues


def get_all_python_files(directory: str = 'src') -> List[str]:
    """Get all Python files in directory."""
    files = []
    for root, _, filenames in os.walk(directory):
        for f in filenames:
            if f.endswith('.py'):
                files.append(os.path.join(root, f))
    return files


# MF012: Context-loaded docs must stay small so per-conversation overhead is bounded.
# When a doc trips this cap, move the oldest fully-resolved issues to the companion
# archive file and leave a one-row summary in the in-file archived-issues table.
# DO NOT raise the limit to make a tripped check pass.
CONTEXT_DOC_LIMITS = {
    # Context trim phase 2c (2026-10-29): 39,210 -> 24,275 B; every trimmed
    # story verbatim in persistent_issues_archive.md (pinned by
    # tests/test_persistent_issues_tells.py). Cap = trimmed x 1.15, ratchet DOWN.
    # ON DEMAND since 2026-11-13 (no longer @-included; tell rows fire via
    # scripts/symptom_tells.py) — the cap stays: an on-demand read still costs.
    '.claude/foundations/persistent_issues.md': 27_500,
    # Roadmap cohesion Q11 (2026-10-19): measured post-migration size x 1.25,
    # ratchet DOWN only. Done items leave the list (Q4) — trim, never raise.
    '.claude/ROADMAP.md': 44_500,  # 35,657 B post-migration x 1.25 = 44,571
    # Context trim pass 2026-10-29: the rules files (26,160 B) were cut to
    # their rules (12,1xx B after the non-author read); stories moved to foundations/rules_evidence.md.
    # Caps = trimmed size x 1.15. Ratchet DOWN only.
    # BYTES, not characters (os.path.getsize; the files carry → ≠ —).
    '.claude/rules/calibrated_claims.md': 5_900,
    '.claude/rules/honest_failure_modes.md': 4_100,
    '.claude/rules/model_advisor.md': 1_800,
    '.claude/rules/security.md': 1_300,
    '.claude/rules/testing.md': 1_300,
    # Context trim phase 2b (2026-10-29): 15,372 → 13,337 B, stories moved to
    # foundations/rules_evidence.md. Cap = trimmed x 1.15. Ratchet DOWN only.
    # 2026-11-23 /doctor trim: 14,561 → 12,455 B (derivable sections moved
    # verbatim to rules_evidence.md) → cap 12,455 x 1.15 = 14,300.
    'CLAUDE.md': 14_300,
}
# The remedy differs per file: following persistent_issues' advice on the
# roadmap would archive LIVE items (non-author pass 2026-10-22).
CONTEXT_DOC_REMEDY = {
    '.claude/foundations/persistent_issues.md':
        "A resolved issue goes to the archive; a long tell row keeps symptom | "
        "class | quick check | trap and moves its story to the archive "
        "verbatim; do not raise the limit.",
    '.claude/ROADMAP.md':
        "A done item leaves the list (one provenance line); trim finished or "
        "won't-do items, never archive live ones; do not raise the limit.",
    'CLAUDE.md':
        "Keep the rule, move its story verbatim to "
        ".claude/foundations/rules_evidence.md; never delete a rule; do not "
        "raise the limit.",
}


def check_context_doc_sizes(repo_root: Optional[str] = None) -> List[LintIssue]:
    """MF012: enforce byte-size caps on docs routinely loaded into model context.

    Claude Code loads EVERY ``.claude/rules/*.md`` into every turn, so a rules
    file with no limit is an error (closed enum, closed consumer — hfm #7),
    and a listed doc that vanished is an error, never a silent pass (hfm #1:
    a rename would otherwise escape its cap unseen)."""
    if repo_root is None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    issues: List[LintIssue] = []
    rules_dir = os.path.join(repo_root, '.claude', 'rules')
    for dirpath, _dirs, names in sorted(os.walk(rules_dir)):
        for name in sorted(names):
            rel = os.path.relpath(os.path.join(dirpath, name),
                                  repo_root).replace(os.sep, '/')
            if name.endswith('.md') and rel not in CONTEXT_DOC_LIMITS:
                issues.append(LintIssue(
                    rel, 0, Severity.ERROR, "MF012",
                    "Loaded into every model turn but has no MF012 limit — "
                    "add it to CONTEXT_DOC_LIMITS at its size x 1.15."))
    for rel_path, limit in CONTEXT_DOC_LIMITS.items():
        full = os.path.join(repo_root, rel_path)
        try:
            size = os.path.getsize(full)
        except OSError as e:
            issues.append(LintIssue(
                rel_path, 0, Severity.ERROR, "MF012",
                f"Capped context doc is unreadable or missing ({e}) — its "
                f"cap cannot be checked; move the limit with the file."))
            continue
        if size > limit:
            issues.append(LintIssue(
                rel_path, 0, Severity.ERROR, "MF012",
                f"File is {size:,} bytes (limit {limit:,}). "
                + CONTEXT_DOC_REMEDY.get(rel_path, "Trim it; do not raise the limit."),
            ))
    return issues


def check_roadmap_rules() -> List[LintIssue]:
    """MF030: the domain roadmap's item rules + public-page drift, so the
    pre-commit / pre-push hooks catch what only the full suite used to
    (non-author pass 2026-10-22). Delegates to scripts/roadmap.py; UNKNOWN
    is a WARNING (unobservable is never a pass, never a false rule failure)."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "mf_roadmap", os.path.join(script_dir, "roadmap.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rc, _items, msgs = mod.problems()
    except Exception as e:  # noqa: BLE001
        return [LintIssue("scripts/roadmap.py", 0, Severity.WARNING, "MF030",
                          f"roadmap check unavailable: {e}")]
    sev = Severity.ERROR if rc == 1 else Severity.WARNING
    return [LintIssue(".claude/ROADMAP.md", 0, sev, "MF030", m) for m in msgs]


def check_exact_positions() -> List[LintIssue]:
    """MF031: no exact map position in any tracked file, .claude/ included
    (2026-12-26: a home, to the metre, was the example in two screens for a
    year). The whole index in every mode; delegates to position_check.py.
    Could not look = an ERROR: the hook shows errors only, and a leak cannot
    be called back."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    try:
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location(
            "mf_position_check", os.path.join(script_dir, "position_check.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        hits = mod.check(Path(script_dir).parent)
    except Exception as e:  # noqa: BLE001
        return [LintIssue("scripts/position_check.py", 0, Severity.ERROR, "MF031",
                          f"position check could not look: {type(e).__name__}")]
    return [LintIssue(f, n, Severity.ERROR, "MF031",
                      "exact map position (5+ decimals): use a public place, 4 decimals "
                      "at most; a home or a site, 2") for f, n in hits]


def check_version_consistency(repo_root: Optional[str] = None) -> List[LintIssue]:
    """MF024: the version SSOT (src/__version__.py) must agree with pyproject +
    README badge/heading + CHANGELOG. Prevents the 4-way version drift the
    2026-07-07 audit found. Delegates to scripts/version_consistency_check.py
    (the standalone, also runnable on its own and mirrored to sister repos).

    repo_root defaults to THIS script's repo (not the cwd — a cwd-relative
    default made `lint.py --all` from any other directory emit a false hard
    ERROR, 2026-07-09 review)."""
    issues: List[LintIssue] = []
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if repo_root is None:
        repo_root = os.path.dirname(script_dir)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    try:
        import version_consistency_check as vcc
    except ImportError as e:
        # Missing the guard itself is a real gap — unobservable is never a pass.
        return [LintIssue("scripts/version_consistency_check.py", 0, Severity.WARNING,
                          "MF024", f"version guard unavailable: {e}")]
    ssot, problems = vcc.check(repo_root)
    if ssot is None:
        return [LintIssue("src/__version__.py", 0, Severity.ERROR, "MF024", problems[0])]
    for msg in problems:
        issues.append(LintIssue("(version)", 0, Severity.ERROR, "MF024", msg))
    return issues


# MF017: hardened systemd units (ProtectHome=read-only) must whitelist all three
# canonical MeshForge data buckets in ReadWritePaths=. The bucket-class taxonomy
# is the contract documented in utils/sandbox_check.py:meshforge_writable_paths.
# Drift between the code's data path (e.g. _meshforge_data_dir() in
# utils/db_inventory.py) and the unit's ReadWritePaths= is the Issue #58 class:
# the service stays "active (running)" while every write fails in a callback
# exception. moc3 ran in that state for 18h on 2026-05-18 before detection.
#
# Audit rule: every contrib/systemd/*.service.in (and any other hardened
# unit template) with ProtectHome=read-only must have ReadWritePaths= that
# covers all three meshforge buckets. Use an inline comment
# "# audit-skip: <reason>" on the ReadWritePaths line to explicitly opt out
# (e.g. for a service that genuinely only needs .config — but think hard,
# because Issue #58 was exactly the case where "only needs .config + .cache"
# turned out to be wrong six months later).
MF017_REQUIRED_BUCKETS = (".config/meshforge", ".local/share/meshforge", ".cache/meshforge")

# D2 (2026-06-20): a hardened unit that declares itself an RNS client must also
# whitelist the RNS storage path, or it has the exact 2026-06-20 wx-total-loss
# EROFS latent (a shared-instance RNS client writes assembled Resources under
# <configdir>/storage; ProtectSystem=strict makes /etc read-only otherwise).
# The unit DECLARES the profile with the marker below (a self-documenting,
# unit-local statement of what it writes); MF017 then requires the derived
# path. The literal mirrors ReticulumPaths.ETC_STORAGE — the SSOT — and a test
# (test_lint_mf017 / test_sandbox_check) pins the two equal so they can't drift.
# The runtime preflight (sandbox_check.meshforge_writable_paths(rns_client=True))
# is the BACKSTOP for an un-marked unit: it probes the real path at startup,
# keyed to the service code, not this declaration.
MF017_RNS_CLIENT_MARKER = "mf-sandbox-requires: rns-storage"
MF017_RNS_STORAGE_PATH = "/etc/reticulum/storage"  # == ReticulumPaths.ETC_STORAGE


def _audit_one_systemd_unit(
    rel_path: str,
    content: str,
    required_buckets: tuple,
) -> List[LintIssue]:
    """Audit one hardened systemd unit for ReadWritePaths bucket coverage.

    Returns issues for this unit only. Outer caller iterates units and
    accumulates. Factored out so a per-unit `audit-skip:` marker doesn't
    suppress later units in the same run (the pre-2026-05-19 shape used
    `return issues` from inside the iteration, which short-circuited the
    entire MF017 audit — pattern-audit Finding #4).
    """
    issues: List[LintIssue] = []
    # Only audit hardened units. Units without ProtectHome (or with
    # ProtectHome=false) aren't subject to the trap.
    if 'ProtectHome=read-only' not in content and 'ProtectHome=yes' not in content:
        return issues

    # Collect every ReadWritePaths line (systemd allows multiple). Each
    # may be a space-separated list. Audit-skip is a per-line marker that
    # suppresses the check for THIS UNIT ONLY.
    whitelisted = []
    rwp_lineno = 0
    for lineno, line in enumerate(content.splitlines(), start=1):
        stripped = line.split('#', 1)[0].strip()
        if stripped.startswith('ReadWritePaths='):
            if '# audit-skip:' in line:
                # Operator explicitly acknowledged the gap on this line.
                # Defer to their judgment for THIS UNIT but keep auditing
                # the rest. Pre-2026-05-19 this returned out of the whole
                # audit function — pattern-audit Finding #4.
                return issues
            if rwp_lineno == 0:
                rwp_lineno = lineno
            rest = stripped[len('ReadWritePaths='):]
            whitelisted.extend(rest.split())

    # If no ReadWritePaths at all, the unit is hardened-without-state —
    # also a smell, but probably intentional (a pure compute service).
    # Don't fire on this case; MF017 is specifically about the trap shape.
    if not whitelisted:
        return issues

    for bucket in required_buckets:
        if not any(bucket in p for p in whitelisted):
            issues.append(LintIssue(
                rel_path, rwp_lineno, Severity.ERROR, "MF017",
                f"hardened systemd unit (ProtectHome=read-only) missing "
                f"'{bucket}' in ReadWritePaths= — Issue #58 class. Add "
                f"'@HOME@/{bucket}' to the ReadWritePaths line, OR mark "
                f"the omission deliberate with an inline "
                f"'# audit-skip: <reason>' comment.",
            ))

    # D2: a unit that DECLARES the rns-client profile must grant the RNS storage
    # path, or it has the 2026-06-20 EROFS latent. Derived requirement, not a
    # per-unit hand-list (the #60 lesson).
    if MF017_RNS_CLIENT_MARKER in content:
        if not any(MF017_RNS_STORAGE_PATH in p for p in whitelisted):
            issues.append(LintIssue(
                rel_path, rwp_lineno, Severity.ERROR, "MF017",
                f"hardened systemd unit declares '{MF017_RNS_CLIENT_MARKER}' "
                f"but ReadWritePaths= is missing '{MF017_RNS_STORAGE_PATH}' — "
                f"the Issue #60 EROFS class. A shared-instance RNS client "
                f"assembles inbound Resources under that path; without it, "
                f"ProtectSystem=strict makes /etc read-only and multi-chunk "
                f"replies drop silently (the 2026-06-20 wx-dark incident). Add "
                f"'{MF017_RNS_STORAGE_PATH}' to the ReadWritePaths line.",
            ))
    return issues


def check_systemd_sandbox_paths(repo_root: str = '.') -> List[LintIssue]:
    """MF017: hardened systemd units must whitelist all three meshforge data buckets."""
    issues: List[LintIssue] = []
    contrib_dir = os.path.join(repo_root, 'contrib', 'systemd')
    if not os.path.isdir(contrib_dir):
        return issues

    for fname in sorted(os.listdir(contrib_dir)):
        if not fname.endswith('.service.in'):
            continue
        full = os.path.join(contrib_dir, fname)
        rel_path = os.path.relpath(full, repo_root)
        try:
            with open(full, 'r', encoding='utf-8') as f:
                content = f.read()
        except OSError:
            continue

        issues.extend(_audit_one_systemd_unit(
            rel_path, content, MF017_REQUIRED_BUCKETS,
        ))
    return issues


# MF018: the In-Domain Principle ratchet. The TUI must let the user do
# everything in the domain — including REPAIR — without quitting to a shell.
# A user-facing "run X manually" / editor-spawn / "run with sudo" string is a
# shell-escape defect (foundations/in_domain_principle.md). We can't fix the
# whole backlog at once, so this is a per-file ratchet: each handler file has a
# frozen baseline count of known escapes; the check ERRORs only when a file
# EXCEEDS its baseline (i.e. new code adds an escape). The baseline can only
# shrink — when an arc closes a gap, drop/decrement its entry here. Same
# regression-prevention shape as MF007's ALLOWLISTED set (Issue #29).
#
# Scope is src/launcher_tui/ — the operator-facing surface the principle
# governs. A legitimate cross-app/protocol case (e.g. an rnid hash to paste
# into Sideband) is exempted with an inline '# in-domain-ok: <reason>' marker.
# The CORRECT way to clear an MF018 failure is an in-app remediation action,
# not the marker.
MF018_SCAN_DIR = os.path.join('src', 'launcher_tui')
MF018_MARKER = '# in-domain-ok:'
MF018_PATTERNS = [
    re.compile(r"(?i)\b(try|run|install|create|copy|start)\b[^\n]{0,40}\bmanually\b"),
    re.compile(r"(?i)\bmanually\b[^\n]{0,30}\b(install|edit|create|copy|restart|run|set)\b"),
    re.compile(r"(?i)run\s+(with sudo|meshforge with sudo|the following|these commands)"),
    re.compile(r"(?i)install[^\n]{0,12}:\s?(sudo )?(apt|pip3?|pipx)\b"),
    re.compile(r"(?i)install (manually )?with[: ]"),
    re.compile(r"subprocess\.(run|call|Popen)\([^\n]*\b(nano|vim?|emacs)\b"),
    re.compile(r"\[\s*editor\b"),
    re.compile(r"(?i)\bpipx reinstall\b"),
    re.compile(r"(?i)(try|find it|run)[: ]\s*(sudo )?(lsof|pkill)\b"),
    # 2026-08-14 (Q3 sweep): the patterns above are prose-shaped ("...
    # manually", "install: apt") — a user-facing string that just PRINTS a
    # command matched none of them, so 39 bare shell instructions sat
    # lint-green for months. These catch the command text itself. Code that
    # BUILDS argv lists (['sudo', 'systemctl', ...]) never contains these
    # substrings, so the patterns only fire on prose/f-strings.
    re.compile(r"(?i)\bsudo\s+(systemctl|apt(-get)?\s+install|"
               r"pip3?\s+install|pipx\b)"),
    re.compile(r"(?i)\b(try|fix|run)\s*:\s*(sudo\s+)?pip3?\s+install"),
    re.compile(r"(?i)\bsystemctl\s+(status|start|stop|restart|enable|"
               r"disable|edit)\s+\S"),
    re.compile(r"(?i)\bjournalctl\s+-[a-z]"),
]

# Frozen 2026-05-29 (the foundation arc), RETIRED 2026-06-16 (the In-Domain arc).
# The backlog only ever shrank; as of the Class 5 install close-out + remainder
# sweep, EVERY src/launcher_tui/ file scans to 0 shell-escapes (real escapes
# closed via in-app actions/pointers; legitimate privilege/cross-app/protocol
# cases carry an inline '# in-domain-ok: <reason>' marker, which the counter
# skips). The baseline is therefore empty: every TUI file has an implicit
# baseline of 0, so ANY new bare shell-escape fails the build. Do NOT re-add
# entries to grant a file headroom — close the escape with an in-app action or
# mark a genuine exception (foundations/in_domain_principle.md).
MF018_BASELINE = {}


def _count_in_domain_escapes(filepath: str) -> tuple:
    """Return (count, [linenos]) of shell-escape patterns, skipping marked lines."""
    n = 0
    hits: List[int] = []
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            for lineno, line in enumerate(f, 1):
                if MF018_MARKER in line:
                    continue
                for pat in MF018_PATTERNS:
                    if pat.search(line):
                        n += 1
                        hits.append(lineno)
                        break
    except (IOError, OSError):
        pass
    return n, hits


def check_in_domain_escapes(files: List[str], repo_root: str = '.') -> List[LintIssue]:
    """MF018: fail when a TUI file exceeds its frozen shell-escape baseline."""
    issues: List[LintIssue] = []
    for f in files:
        rel = os.path.relpath(f, repo_root) if os.path.isabs(f) else f
        rel = rel.replace(os.sep, '/')
        if not rel.startswith('src/launcher_tui/') or not rel.endswith('.py'):
            continue
        if not os.path.isfile(f):
            continue
        count, hits = _count_in_domain_escapes(f)
        baseline = MF018_BASELINE.get(rel, 0)
        if count > baseline:
            issues.append(LintIssue(
                rel, hits[-1] if hits else 0, Severity.ERROR, "MF018",
                f"{count} shell-escape pattern(s) — baseline {baseline}. New TUI "
                f"code must offer an in-app action, not a shell instruction "
                f"(foundations/in_domain_principle.md). Resolve with an in-app "
                f"remediation; for a legitimate cross-app/protocol case add an "
                f"inline '# in-domain-ok: <reason>' marker. The baseline only shrinks.",
            ))
    return issues


# MF025: the file-size ratchet. CLAUDE.md has said "ALWAYS split files
# exceeding 1,500 lines" since the foundation docs — but nothing enforced it,
# and by 2026-07-13 five src/ files had silently drifted past the cap (the
# worst, watchdog_probes_drift.py, to 2,625). Same lesson as Issue #29 and
# the model-agnostic-harness principle: a rule that lives in model memory is
# a house of cards; a rule that lives in an executable gate survives model
# handoffs. Ratchet shape mirrors MF018: known offenders are FROZEN at their
# 2026-07-13 line counts and may only shrink; everything else (and any new
# file) fails above the limit. When an arc splits a baseline file, delete its
# entry. DO NOT add entries to grant new headroom — split the file.
MF025_LINE_LIMIT = 1_500

# Frozen 2026-07-13. Entries may only shrink or be deleted — NEVER add one to
# grant headroom; split the file instead. All five original offenders were split
# under the 1,500-line cap 2026-07-14 (node_history → node_history_config;
# watchdog_probes_drift → +liveness +env; watchdog_probes_gateway → +gateway_flow;
# map_data_collector → +_map_collector_config; rns_bridge → +bridge_rns_events_mixin),
# so the baseline is now EMPTY: every src/ python file must be ≤ 1,500 lines.
MF025_BASELINE = {}


def check_file_size_ratchet(files: List[str], repo_root: Optional[str] = None) -> List[LintIssue]:
    """MF025: fail when a src/ python file exceeds 1,500 lines (or, for a
    frozen-baseline offender, exceeds its frozen size).

    repo_root defaults to THIS script's repo, not the cwd — a cwd-relative
    default silently mis-shapes `rel` for absolute-path args run from
    elsewhere, and the startswith('src/') filter then skips every file
    (gate reads green while checking nothing — the MF024 lesson)."""
    if repo_root is None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    issues: List[LintIssue] = []
    for f in files:
        rel = os.path.relpath(f, repo_root) if os.path.isabs(f) else f
        rel = rel.replace(os.sep, '/')
        if not rel.startswith('src/') or not rel.endswith('.py'):
            continue
        if not os.path.isfile(f):
            continue
        try:
            with open(f, 'r', encoding='utf-8', errors='ignore') as fh:
                lines = sum(1 for _ in fh)
        except (IOError, OSError):
            continue
        limit = max(MF025_LINE_LIMIT, MF025_BASELINE.get(rel, 0))
        if lines > limit:
            frozen = rel in MF025_BASELINE
            issues.append(LintIssue(
                rel, lines, Severity.ERROR, "MF025",
                f"{lines:,} lines exceeds the "
                f"{'frozen baseline of ' + format(limit, ',') if frozen else '1,500-line cap'}"
                f" — split the file (CLAUDE.md size rule). The baseline only "
                f"shrinks; do not add or raise entries to grant headroom.",
            ))
    return issues


# MF026: config/state persistence must be ATOMIC. Ported from the
# meshing_around_meshforge client repo (2026-07-16 adversarial pass, MED3): a
# CONFIG or STATE file written with a truncating in-place write (os.O_TRUNC, or
# `open(path, "w")` + json/yaml.dump / .write) is left torn or empty if the box
# loses power mid-write — a real event on the fleet's SD-card Pis that strands
# the operator's config. Route such writes through `utils.paths.atomic_write_text`
# (temp-in-same-dir + fsync + os.replace) or `mini_dudeai._util.atomic_write_json`.
#
# Two legs: (1) `os.O_TRUNC` is BANNED outright (the fd-dance that node_tracker
# already replaced — a pure regression guard). (2) `open(<config path>, "w")` is
# ratcheted against a FROZEN baseline (MF025-style): the config/state hints below
# separate real config writes from the repo's many benign report/cache/pid/log
# writes. Baseline only SHRINKS; a NEW config write fails the build. A line that
# is genuinely atomic (writes a temp it then os.replace()s) may carry a trailing
# `# atomic-write-ok` marker.
MF026_OTRUNC = re.compile(r'\bos\.O_TRUNC\b')
MF026_OPENW = re.compile(r'open\(([^,]+),\s*["\']w["\']')
MF026_HINT = re.compile(r'(conf|config|overlay|state|settings|deployment|acl|credential|psk)', re.I)
MF026_EXCL = re.compile(
    r'(output|tmp|temp|cache|pid|log|report|\.html|\.csv|\.geojson|\.png|'
    r'nodes_path|edges_path|visuali[sz]|export|history|snapshot|status)', re.I)
MF026_MARKER = '# atomic-write-ok'

# Frozen 2026-07-16. Pre-existing non-atomic config/state writes, per file.
# Entries may only SHRINK (route the write through atomic_write_text and drop the
# entry) — never add one to grant headroom. A file exceeding its count means a
# NEW non-atomic config write was introduced.
MF026_BASELINE = {
    'src/gateway/config.py': 1,
    'src/launcher.py': 1,
    'src/launcher_tui/handlers/ai_tools.py': 1,
    'src/launcher_tui/handlers/extensions.py': 1,
    'src/launcher_tui/handlers/fleet_backup.py': 1,
    'src/monitor.py': 1,
    'src/plugins/eas_alerts.py': 1,
    'src/utils/webhooks.py': 1,
}


def check_config_atomicity(files: List[str], repo_root: Optional[str] = None) -> List[LintIssue]:
    """MF026: torn-write guard for config/state persistence (see notes above)."""
    if repo_root is None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    issues: List[LintIssue] = []
    for f in files:
        rel = os.path.relpath(f, repo_root) if os.path.isabs(f) else f
        rel = rel.replace(os.sep, '/')
        if not rel.startswith('src/') or not rel.endswith('.py'):
            continue
        if not os.path.isfile(f):
            continue
        try:
            with open(f, 'r', encoding='utf-8', errors='ignore') as fh:
                lines = fh.read().splitlines()
        except (IOError, OSError):
            continue
        config_writes = 0
        for i, line in enumerate(lines, 1):
            if MF026_MARKER in line:
                continue
            if MF026_OTRUNC.search(line):
                issues.append(LintIssue(
                    rel, i, Severity.ERROR, "MF026",
                    "os.O_TRUNC truncating write — route through "
                    "utils.paths.atomic_write_text (temp + os.replace).",
                ))
                continue
            m = MF026_OPENW.search(line)
            if m and MF026_HINT.search(m.group(1)) and not MF026_EXCL.search(m.group(1)):
                config_writes += 1
        baseline = MF026_BASELINE.get(rel, 0)
        if config_writes > baseline:
            frozen = rel in MF026_BASELINE
            issues.append(LintIssue(
                rel, 0, Severity.ERROR, "MF026",
                f"{config_writes} non-atomic config/state open('w') write(s) — "
                f"baseline {baseline}. Route new config/state writes through "
                f"utils.paths.atomic_write_text (temp + fsync + os.replace). The "
                f"baseline only shrinks"
                + (" (this file has a frozen baseline)." if frozen else "."),
            ))
    return issues


# MF021: the mini-dudeai observation-only invariant. mini-dudeai is a
# deterministic, dependency-free stdlib rule-loop agent. Its doctrine is that
# the engine and ALL built-in sources/actions OBSERVE the system (read files,
# parse /proc, http GET) but NEVER EXECUTE it — no subprocess, no systemctl, no
# os.system/popen/exec, no Popen, no shell=True. This was true by grep but had
# no automated guard (unlike Issue #29's MF007/008/009/019). MF021 pins it.
#
# Scope is deliberately narrow: engine.py + sources/*.py + actions/*.py. NOT
# rollup.py / dreams.py (cloud-session orchestration tools that legitimately
# ssh-fan the fleet and are NOT engine/sources/actions). The check is on CODE
# lines only — a token in a comment or docstring is fine (e.g. boot_health.py's
# module docstring "mini-dudeai is observation-only (no subprocess)").
MF021_SCAN_ROOTS = (
    os.path.join('src', 'mini_dudeai', 'engine.py'),
    os.path.join('src', 'mini_dudeai', 'sources'),
    os.path.join('src', 'mini_dudeai', 'actions'),
)
# Word-boundary patterns for the forbidden execution surfaces. shell=True is a
# kwarg (allow optional whitespace around the =).
MF021_FORBIDDEN = (
    (re.compile(r'\bsubprocess\b'), 'subprocess'),
    (re.compile(r'\bsystemctl\b'), 'systemctl'),
    (re.compile(r'\bos\.system\b'), 'os.system'),
    (re.compile(r'\bos\.popen\b'), 'os.popen'),
    (re.compile(r'\bos\.exec\w*\b'), 'os.exec*'),
    (re.compile(r'\bPopen\b'), 'Popen'),
    (re.compile(r'\bshell\s*=\s*True\b'), 'shell=True'),
)


def _mf021_code_lines(content: str):
    """Yield (lineno, code_text) for lines outside comments and docstrings.

    Tracks triple-quoted string state so a forbidden token mentioned in a
    docstring is not flagged; strips trailing ``# ...`` inline comments from
    code lines. Conservative: a line that opens/closes a docstring is treated
    as docstring (not code), matching how the other rules skip string-literal
    lines. A one-line triple-quoted docstring on its own line is skipped too.
    """
    in_docstring = False
    doc_delim = ''
    for lineno, raw in enumerate(content.splitlines(), 1):
        stripped = raw.strip()
        if in_docstring:
            # Look for the closing delimiter on this line.
            if doc_delim in stripped:
                in_docstring = False
            continue
        # A line that starts a docstring/triple-quoted block.
        for delim in ('"""', "'''"):
            if stripped.startswith(delim) or stripped.startswith('r' + delim) \
                    or stripped.startswith('f' + delim):
                body = stripped.split(delim, 1)[1]
                # Closed on the same line? (e.g. a one-line docstring)
                if delim in body:
                    body = ''  # whole thing is a string literal — skip
                else:
                    in_docstring = True
                    doc_delim = delim
                break
        else:
            # Not a docstring opener. Skip pure comment lines.
            if stripped.startswith('#'):
                continue
            # Strip an inline comment tail (best-effort; not quote-aware, but
            # the forbidden tokens are distinctive enough that a token only in
            # a trailing comment is exceedingly rare and erring toward the
            # invariant is the safe direction).
            code = raw.split('#', 1)[0]
            yield lineno, code
            continue
        # If we entered a docstring on this opener line, nothing to yield.
        continue


def _mf021_scan_file(filepath: str, rel_path: str) -> List[LintIssue]:
    issues: List[LintIssue] = []
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
    except (IOError, OSError):
        return issues
    for lineno, code in _mf021_code_lines(content):
        for pattern, token in MF021_FORBIDDEN:
            if pattern.search(code):
                issues.append(LintIssue(
                    rel_path, lineno, Severity.ERROR, "MF021",
                    f"'{token}' in mini-dudeai {rel_path} — the engine, sources "
                    f"and actions are OBSERVATION-ONLY (read state, never execute "
                    f"it). No subprocess/systemctl/os.system/popen/exec/Popen/"
                    f"shell=True. If you need to run something, it belongs in a "
                    f"cloud-session tool (rollup.py), not the deterministic loop.",
                ))
    return issues


def check_mini_dudeai_observation_only(repo_root: str = '.') -> List[LintIssue]:
    """MF021: pin the mini-dudeai observation-only invariant (no execution)."""
    issues: List[LintIssue] = []
    for root in MF021_SCAN_ROOTS:
        full = os.path.join(repo_root, root)
        if os.path.isfile(full):
            rel = os.path.relpath(full, repo_root).replace(os.sep, '/')
            issues.extend(_mf021_scan_file(full, rel))
        elif os.path.isdir(full):
            for fname in sorted(os.listdir(full)):
                if not fname.endswith('.py'):
                    continue
                fpath = os.path.join(full, fname)
                rel = os.path.relpath(fpath, repo_root).replace(os.sep, '/')
                issues.extend(_mf021_scan_file(fpath, rel))
    return issues


# ─────────────────────────────────────────────────────────────────────────
# MF022: pip/apt hygiene in shell installers (install-hardening arc).
# Shell scripts must route package installs through scripts/lib/install_common.sh
# so pip-presence (ensure_pip), PEP 668, and the REAL exit code are handled —
# the fresh-user "had to install pip by hand" failure + the configure_gateway
# `pip … | tail` exit-code mask. `lint_file` is .py-only, so (like MF014) MF022
# scans shell files via its own pass.
# ─────────────────────────────────────────────────────────────────────────
MF022_SCAN_EXTENSIONS = {'.sh', '.bash'}

# The lib DEFINES the sanctioned wrappers (it legitimately constructs `pip
# install` / `apt-get install`); lint.py + the rule's own test carry example
# strings. Exempt them.
MF022_ALLOWED_FILES = {
    'scripts/lib/install_common.sh',
    'scripts/lint.py',
    'tests/test_lint_mf022.py',
    # The hook's pin carries every example shape as a quoted argument string.
    'tests/test_exit_code_mask_guard.sh',
}

MF022_PIPE_MASK = re.compile(r'\bpip3?\s+install\b.*\|\s*(tail|head)\b')

# Layer A (2026-09-07): the exit-code mask is NOT a pip property. Defect 3 of
# the exit-code-gate plan was "printed rc=0 that was head's exit code from a
# pipeline, not python's", and it RECURRED that same day in a session that had
# just named the class. CLAUDE.md states the rule generally ("never pytest |
# tail — the exit code is tail's").
#
# Discriminator: piping to head/tail is perfectly fine for DISPLAY. It is only
# a defect when the pipeline's exit status is then CONSUMED. Consumption
# (statement-aware since 2026-09-09, review pass 4 findings 5-8) is any of:
#   * `$?` read in the NEXT statement (`; rc=$?`, next line, blank lines and
#     `# comments` skipped, `\`-continuations joined) — or later in the same
#     statement after the pipe (a quoted remote command: `ssh box 'x | head;
#     echo $?'`);
#   * `&&` / `||` after the pipeline (`| tail -3 && echo GREEN`), except the
#     explicit discard `|| true` / `|| :`;
#   * the pipeline is the condition of `if`/`elif`/`while`/`until`/`!`.
# It is NOT consumption when another statement sits between the pipe and the
# `$?` read (`cmd > log 2>&1; rc=$?; cat log | tail -3` — the $? belongs to
# `cmd`; that was the 1c false-positive class), except pure-output `echo` /
# `printf` statements that read nothing, which are skipped (up to 3). An
# earlier `set -o pipefail` makes the pipeline's status the command's, so it
# exempts. Quote tracking is a real state machine, so an apostrophe inside
# double quotes is literal — the old per-line parity count went blind on
# `echo "Bob's run"; git log | head -3; rc=$?` (finding 6).
MF022_VERDICT_CMDS = (
    'pytest', 'python3', 'python', 'gh', 'git', 'systemctl', 'curl', 'ssh',
    'lint.py', 'honest_status.sh',
)
MF022_EXITCODE_MASK = re.compile(
    r'\b(' + '|'.join(re.escape(c) for c in MF022_VERDICT_CMDS)
    + r')\b.*\|\s*(tail|head)\b')
MF022_USES_RC = re.compile(r'\$\?|\$\{\?\}')
MF022_PIPEFAIL = re.compile(r'\bset\s+-[A-Za-z]*o\s+pipefail\b')
MF022_CONDITIONAL = re.compile(r'^\s*(if|elif|while|until)\s|^\s*!\s')
MF022_PURE_OUTPUT = re.compile(r'^\s*(echo|printf)\b')
MF022_DISCARD = re.compile(r'^\s*(true|:)\s*$')
MF022_BARE_PIP = re.compile(r'\bpip3?\s+install\b')
MF022_APT_SWALLOW = re.compile(r'\bapt(-get)?\s+install\b.*&>\s*/dev/null')


def _shell_quote_state(text: str, upto: int = None):
    """Walk `text` (to `upto`, default end) with a small shell lexer and return
    the quote mode at that position: '' (unquoted), "'" (single / $'…'),
    '"' (double). `$(…)` and backticks push a fresh unquoted context, so a
    `"$(x "y")"` nest does not flip the outer state. Backslash escapes the
    next char outside single quotes. A real state machine, not a parity
    count: an apostrophe inside double quotes is literal (finding 6)."""
    end = len(text) if upto is None else upto
    stack = ['']
    i = 0
    while i < end:
        c = text[i]
        mode = stack[-1]
        if mode == "'":
            if c == "'":
                stack[-1] = ''
        elif mode == '$':          # $'…' ANSI-C quoting: backslash escapes
            if c == '\\':
                i += 1
            elif c == "'":
                stack[-1] = ''
        elif mode == '"':
            if c == '\\':
                i += 1
            elif c == '"':
                stack[-1] = ''
            elif c == '$' and text[i + 1:i + 2] == '(':
                stack.append(''); i += 1
            elif c == '`':
                stack.append('')
            elif c == ')' and len(stack) > 1 and stack[-2] == '':
                pass
        else:                      # unquoted
            if c == '\\':
                i += 1
            elif c == "'":
                stack[-1] = "'"
            elif c == '"':
                stack[-1] = '"'
            elif c == '$' and text[i + 1:i + 2] == "'":
                stack[-1] = '$'; i += 1
            elif c == '$' and text[i + 1:i + 2] == '(':
                stack.append(''); i += 1
            elif c == '`':
                if len(stack) > 1:
                    stack.pop()
                else:
                    stack.append('')
            elif c == ')' and len(stack) > 1:
                stack.pop()
        i += 1
    m = stack[-1]
    return "'" if m == '$' else m


def _match_in_quotes(line: str, pos: int) -> bool:
    """True when the match at `pos` sits inside a quoted string — i.e. it is a
    fix-hint / echo / dry-run preview, not an actual command."""
    return _shell_quote_state(line, pos) != ''


def _shell_statements(text: str):
    """Split shell text into (lineno, statement, following_separator) at the
    UNQUOTED top-level separators `;`, `&&`, `||`, `&` and newline. Comments
    are dropped, `\\`-newline continuations joined (the statement keeps the
    line number it started on), and `$(…)` / backtick bodies stay inside
    their statement. Redirection `&` (`2>&1`, `&>`, `<&`) is not a separator."""
    out = []
    stack = ['']
    buf = []
    lineno = 1
    start = 1
    i = 0
    n = len(text)

    def flush(sep):
        nonlocal buf, start
        out.append((start, ''.join(buf), sep))
        buf = []
        start = lineno

    while i < n:
        c = text[i]
        mode = stack[-1]
        nxt = text[i + 1:i + 2]
        if mode == "'":
            buf.append(c)
            if c == "'":
                stack[-1] = ''
        elif mode == '$':
            buf.append(c)
            if c == '\\':
                buf.append(nxt); i += 1
            elif c == "'":
                stack[-1] = ''
        elif mode == '"':
            buf.append(c)
            if c == '\\':
                buf.append(nxt); i += 1
                if nxt == '\n':
                    lineno += 1
            elif c == '"':
                stack[-1] = ''
            elif c == '$' and nxt == '(':
                buf.append(nxt); i += 1; stack.append('')
            elif c == '`':
                stack.append('')
            elif c == '\n':
                lineno += 1
        else:
            if c == '\\':
                if nxt == '\n':
                    buf.append(' '); lineno += 1; i += 2
                    continue
                buf.append(c); buf.append(nxt); i += 1
            elif c == '#' and (not buf or buf[-1] in ' \t' or buf[-1] == '\n'
                               or ''.join(buf).strip() == ''):
                j = text.find('\n', i)
                i = n if j < 0 else j
                continue
            elif c == "'":
                buf.append(c); stack[-1] = "'"
            elif c == '"':
                buf.append(c); stack[-1] = '"'
            elif c == '$' and nxt == "'":
                buf.append(c); buf.append(nxt); i += 1; stack[-1] = '$'
            elif c == '$' and nxt == '(':
                buf.append(c); buf.append(nxt); i += 1; stack.append('')
            elif c == '`':
                buf.append(c)
                if len(stack) > 1:
                    stack.pop()
                else:
                    stack.append('')
            elif c == ')' and len(stack) > 1:
                buf.append(c); stack.pop()
            elif len(stack) > 1:
                buf.append(c)
                if c == '\n':
                    lineno += 1
            elif c == '\n':
                if ''.join(buf).rstrip().endswith('|'):   # `cmd |` + newline = one pipeline
                    buf.append(' '); lineno += 1
                else:
                    flush('\n'); lineno += 1; start = lineno
            elif c == ';':
                flush(';')
            elif c == '&' and nxt == '&':
                flush('&&'); i += 1
            elif c == '|' and nxt == '|':
                flush('||'); i += 1
            elif c == '&' and nxt != '>' and not (buf and buf[-1] in '<>'):
                flush('&')
            else:
                buf.append(c)
        i += 1
    if ''.join(buf).strip():
        flush('')
    return out


def mf022_exit_code_mask_findings(text: str) -> List[dict]:
    """The MF022 exit-code-mask predicate — THE single implementation, shared
    by the shell-file scan below and by the PreToolUse hook
    `.claude/hooks/exit_code_mask_guard.sh` (which imports it rather than
    re-implementing it; honest_failure_modes #5). Returns one dict per masked
    verdict: {lineno, verdict_cmd, pipe_cmd, how} where `how` is 'rc-read',
    '&&', '||' or 'conditional'. Empty list = clean."""
    stmts = [s for s in _shell_statements(text) if s[1].strip()]
    findings: List[dict] = []
    pipefail = False
    for idx, (ln, stmt, sep) in enumerate(stmts):
        pf = MF022_PIPEFAIL.search(stmt)
        if pf and not _match_in_quotes(stmt, pf.start()):
            pipefail = True
        if pipefail:
            continue
        m = MF022_EXITCODE_MASK.search(stmt)
        if not m or _match_in_quotes(stmt, m.start()):
            continue
        if pf and pf.start() < m.start(2):      # `ssh box 'set -o pipefail; …'`
            continue
        how = None
        if MF022_CONDITIONAL.match(stmt):
            how = 'conditional'
        elif MF022_USES_RC.search(stmt, m.end()):
            how = 'rc-read'
        elif sep in ('&&', '||'):
            nxt_stmt = stmts[idx + 1][1] if idx + 1 < len(stmts) else ''
            if not (sep == '||' and MF022_DISCARD.match(nxt_stmt)):
                how = sep
        else:
            for _ln2, s2, _sep2 in stmts[idx + 1:idx + 4]:
                rc = MF022_USES_RC.search(s2)
                if rc and _shell_quote_state(s2, rc.start()) != "'":
                    how = 'rc-read'
                    break
                if MF022_PURE_OUTPUT.match(s2):
                    continue
                break
        if how:
            findings.append({'lineno': ln, 'verdict_cmd': m.group(1),
                             'pipe_cmd': m.group(2), 'how': how})
    return findings


def _mf022_mask_message(f: dict) -> str:
    if f['how'] == 'rc-read':
        consumed = "and then $? is read"
    elif f['how'] == 'conditional':
        consumed = "and used as an if/while condition"
    else:
        consumed = f"and its status is consumed by `{f['how']}`"
    return (f"'{f['verdict_cmd']}' piped to {f['pipe_cmd']} {consumed} — "
            "that is the PIPE's exit code, not the command's. Capture the "
            "real rc first (`cmd >log 2>&1; rc=$?`) and read the log after")


def _check_pip_invocations_in_file(filepath: str, rel_path: str) -> List[LintIssue]:
    issues: List[LintIssue] = []
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()
        masks = {}
        for finding in mf022_exit_code_mask_findings(''.join(lines)):
            masks.setdefault(finding['lineno'], finding)
        for lineno, line in enumerate(lines, 1):
                if line.lstrip().startswith('#'):
                    continue
                if lineno in masks:
                    issues.append(LintIssue(
                        rel_path, lineno, Severity.ERROR, "MF022",
                        _mf022_mask_message(masks[lineno]),
                    ))
                    continue
                m = MF022_PIPE_MASK.search(line)
                if m and not _match_in_quotes(line, m.start()):
                    issues.append(LintIssue(
                        rel_path, lineno, Severity.ERROR, "MF022",
                        "pip install piped to tail/head masks pip's exit code — route "
                        "through mf_pip_install (scripts/lib/install_common.sh) and check rc",
                    ))
                    continue
                m = MF022_BARE_PIP.search(line)
                if (m and not _match_in_quotes(line, m.start())
                        and '-m pip' not in line and 'mf_pip_install' not in line):
                    issues.append(LintIssue(
                        rel_path, lineno, Severity.WARNING, "MF022",
                        "bare 'pip install' in a shell script — route through mf_pip_install "
                        "(scripts/lib/install_common.sh) for pip-presence + PEP 668 + checked rc",
                    ))
                    continue
                m = MF022_APT_SWALLOW.search(line)
                if m and not _match_in_quotes(line, m.start()):
                    issues.append(LintIssue(
                        rel_path, lineno, Severity.WARNING, "MF022",
                        "apt-get install with &>/dev/null hides the failure reason — "
                        "use mf_apt_install (scripts/lib/install_common.sh)",
                    ))
    except (IOError, OSError):
        pass
    return issues


def _mf022_exempt(rel_path: str) -> bool:
    if rel_path in MF022_ALLOWED_FILES:
        return True
    ext = os.path.splitext(rel_path)[1].lower()
    return ext not in MF022_SCAN_EXTENSIONS


def check_pip_invocations_in_files(files: List[str], repo_root: str = '.') -> List[LintIssue]:
    """MF022: scan a specific set of files (e.g. staged) for shell pip/apt hygiene."""
    issues: List[LintIssue] = []
    for f in files:
        rel_path = os.path.relpath(f, repo_root) if os.path.isabs(f) else f
        if _mf022_exempt(rel_path) or not os.path.isfile(f):
            continue
        issues.extend(_check_pip_invocations_in_file(f, rel_path))
    return issues


def check_pip_invocations_full_tree(repo_root: str = '.') -> List[LintIssue]:
    """MF022: scan the whole repo tree's shell scripts for pip/apt hygiene."""
    issues: List[LintIssue] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in MF014_SCAN_EXCLUDE_DIRS]
        rel_root = os.path.relpath(root, repo_root)
        for filename in files:
            rel_path = os.path.normpath(os.path.join(rel_root, filename)) if rel_root != '.' else filename
            if _mf022_exempt(rel_path):
                continue
            issues.extend(_check_pip_invocations_in_file(os.path.join(root, filename), rel_path))
    return issues


# ─────────────────────────────────────────────────────────────────────────
# MF023: serving never blocks on collection — bounded-collect chokepoint.
#
# Invariant 1 of the recurring map-wedge class (#17/#70/#71/#73/#75/#76 +
# 2026-06-23 spin): the meshtastic interface constructor blocks until the full
# nodedb sync completes, and a wedged daemon can stall it up to its ~900s idle
# cap. If a serving/collection path creates that interface OUTSIDE the bounded
# worker, it can pin the map collector's _collect_lock and wedge every
# /api/nodes/geojson + /api/network/topology request behind it. So the blocking
# create (_create_interface, the connection-manager method that does the sync)
# must live ONLY inside _collect_interface_bounded. Mirror of MF019's chokepoint
# shape (raw TCPInterface/SerialInterface construction is already MF007's job).
# AST-scoped because the rule is "which function is this call in", not a regex.
# ─────────────────────────────────────────────────────────────────────────
MF023_SCAN_FILES = (
    os.path.join('src', 'utils', '_map_collector_meshtastic.py'),
)
MF023_BOUNDED_HELPER = '_collect_interface_bounded'
MF023_BLOCKING_CALLS = {'_create_interface'}


def _mf023_call_name(func) -> str:
    """Last attribute/name of a call target: manager._create_interface -> the
    attr; TCPInterface(...) -> the name. '' for anything else."""
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ''


def _mf023_scan_file(filepath: str, rel_path: str) -> List[LintIssue]:
    issues: List[LintIssue] = []
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            src = f.read()
    except (IOError, OSError):
        return issues
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return issues  # py_compile / the parser-based rules surface syntax errors

    def walk(node, func_stack):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Nested fns (e.g. the bounded helper's _worker) inherit the
                # ancestry, so a call inside _worker still counts as "inside
                # _collect_interface_bounded".
                walk(child, func_stack + [child.name])
                continue
            if isinstance(child, ast.Call):
                name = _mf023_call_name(child.func)
                if name in MF023_BLOCKING_CALLS and MF023_BOUNDED_HELPER not in func_stack:
                    issues.append(LintIssue(
                        rel_path, child.lineno, Severity.ERROR, "MF023",
                        f"'{name}()' (blocking meshtastic nodedb sync) called "
                        f"outside {MF023_BOUNDED_HELPER}() — serving must never "
                        f"block on collection. Route it through the bounded "
                        f"helper so a wedged daemon can't pin _collect_lock (the "
                        f"2026-06-23 moc1 spin). If a new call site is genuinely "
                        f"bounded/isolated, add it to MF023_BLOCKING_CALLS' "
                        f"allowlist in lint.py + TestServingNeverBlocksOnCollection."
                    ))
            walk(child, func_stack)

    walk(tree, [])
    return issues


def check_bounded_collect_chokepoint(repo_root: str = '.') -> List[LintIssue]:
    """MF023: confine the blocking meshtastic nodedb sync to the bounded helper."""
    issues: List[LintIssue] = []
    for rel in MF023_SCAN_FILES:
        full = os.path.join(repo_root, rel)
        if os.path.isfile(full):
            r = os.path.relpath(full, repo_root).replace(os.sep, '/')
            issues.extend(_mf023_scan_file(full, r))
    return issues


MF028_SAVER = re.compile(r'^_(save|write|persist)_')


def check_state_saver_swallow(files: List[str],
                              repo_root: Optional[str] = None) -> List[LintIssue]:
    """MF028: a state saver's swallowed write failure must leave a witness.

    The 2026-09-02 falsifiability audit found TEN ``_save_*`` helpers across
    the watchdog probe modules ending in ``except OSError: pass``. Each was a
    detector that could never fire on an unwritable state dir (the #60
    sandbox-drift class): the paired loader read the missing file as "no
    baseline / streak 0", so every tick was a first sighting, forever, and
    nothing anywhere recorded that the write had failed. The parity saver had
    been cured of exactly this on 2026-07-21 (witness) + 2026-07-26
    (in-process fallback); the copies were not.

    Rule: inside a ``_save_*`` / ``_write_*`` / ``_persist_*`` function in a
    watchdog_probe* module, an ``except`` handler must contain a witness — a
    call (``note_state_write_failure``, a logger), an assignment (a counter),
    a ``raise``, or a non-None ``return`` the caller reads. A handler whose
    body is only ``pass`` / bare ``return`` / ``return None`` is dark.
    """
    issues: List[LintIssue] = []
    for path in files:
        base = os.path.basename(path)
        if not (base.startswith('watchdog_probe') and base.endswith('.py')):
            continue
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                tree = ast.parse(fh.read())
        except (OSError, SyntaxError):
            continue
        for fn in ast.walk(tree):
            if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and MF028_SAVER.match(fn.name)):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                witnessed = False
                for sub in ast.walk(node):
                    if isinstance(sub, (ast.Call, ast.Assign, ast.AugAssign,
                                        ast.AnnAssign, ast.Raise)):
                        witnessed = True
                        break
                    if isinstance(sub, ast.Return) and sub.value is not None \
                            and not (isinstance(sub.value, ast.Constant)
                                     and sub.value.value is None):
                        witnessed = True
                        break
                if not witnessed:
                    issues.append(LintIssue(
                        path, node.lineno, Severity.ERROR, 'MF028',
                        f"{fn.name}: except-handler swallows a state write "
                        f"failure with no witness — the paired loader will "
                        f"read the missing file as 'no baseline', so the "
                        f"detector can never fire and nothing records why "
                        f"(the #60 class). Call "
                        f"probe_core.note_state_write_failure(path, e) and "
                        f"keep an in-process copy of the value."))
    return issues


def check_probe_fail_dark(files: List[str],
                          repo_root: Optional[str] = None) -> List[LintIssue]:
    """MF027: a probe's error path must leave a witness, never go dark.

    THE defect class (#80: 18/18 findings one class; build:fix doctrine
    2026-07-29): a degraded internal state mapped to a valid-looking value.
    In a ``probe_*`` function, an ``except`` handler that ``return None``
    (or bare ``return``) WITHOUT calling ``note_disposition`` in the same
    handler is byte-identical to "all is well" at every consumer — the
    observation channel failed and nothing can ever see that it failed
    (honest_failure_modes #2/#9). ``return Signal(...)`` from a handler is
    the opposite of dark (the probe firing) and is deliberately allowed;
    helpers that are not ``probe_*`` entry points own their own contracts.

    Scope: src/utils/watchdog_probe*.py. AST-based; a file that fails to
    parse is skipped here (the syntax error fails the commit elsewhere).
    Compiled from prose (the checklist) into a gate per the doctrine's own
    rule 1: gated classes stop recurring, prose rules do not.

    NOT widened for helper indirection (considered and REVERTED 2026-08-09).
    A first pass let a handler witness via a same-module ``_note_*`` helper that
    contained a ``note_disposition`` call. Attacking it took one fixture: a
    helper that notes on ONE branch and stays silent on the other passes that
    check and still goes dark. Closing that hole needs flow analysis — real
    over-engineering for a gate this cheap.

    The right shape is on the PROBE side, not in the gate: a shared classifier
    should RETURN ``(disposition, reason)`` and let the handler make the literal
    ``note_disposition`` call. One copy of the decision logic, a witness the
    gate can actually see, and no relaxation. See ``_classify_dups_unreachable``
    in watchdog_probes_gateway.py for the pattern.
    """
    issues: List[LintIssue] = []
    for path in files:
        base = os.path.basename(path)
        if not (base.startswith('watchdog_probe') and base.endswith('.py')):
            continue
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                tree = ast.parse(fh.read())
        except (OSError, SyntaxError):
            continue
        for fn in ast.walk(tree):
            if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and fn.name.startswith('probe_')):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                dark = [
                    n for n in ast.walk(node) if isinstance(n, ast.Return)
                    and (n.value is None
                         or (isinstance(n.value, ast.Constant)
                             and n.value.value is None))
                ]
                if not dark:
                    continue
                called = {
                    getattr(c.func, 'id', getattr(c.func, 'attr', ''))
                    for c in ast.walk(node) if isinstance(c, ast.Call)
                }
                if 'note_disposition' not in called:
                    issues.append(LintIssue(
                        path, node.lineno, Severity.ERROR, 'MF027',
                        f"{fn.name}: except-handler returns None with no "
                        f"note_disposition — a failed observation channel "
                        f"reads as 'all is well' at every consumer, forever "
                        f"(fail-dark; honest_failure_modes #2/#9). Note a "
                        f"disposition ('indeterminate'/'inert' with the "
                        f"reason) before returning."))
    return issues


def check_in_domain_escapes_full_tree() -> List[LintIssue]:
    """MF018 over every TUI file (the non-staged twin of check_in_domain_escapes)."""
    return check_in_domain_escapes(get_all_python_files(MF018_SCAN_DIR))


# THE per-file lint set (2026-11-23 seam). `--staged` (pre-commit) and the
# post-edit hook (scripts/lint_hook.py) both call per_file_issues(), so they
# cannot disagree about what "lint this file" means — round 1 of the hook kept
# its own list, missed MF018, and passed absolute paths where pre-commit passes
# repo-relative ones ('/tests/' exemptions flipped → MF007 missed). Every
# check_* below MUST be classified in exactly one tuple — closed enum, pinned
# by tests/test_lint_hook_mode.py::TestSeamParity.
PER_FILE_CHECKS = (
    check_operator_values_in_files,   # MF014
    check_pip_invocations_in_files,   # MF022
    check_in_domain_escapes,          # MF018
    check_file_size_ratchet,          # MF025
    check_config_atomicity,           # MF026
    check_probe_fail_dark,            # MF027
    check_state_saver_swallow,        # MF028
)
WHOLE_TREE_CHECKS = (
    check_context_doc_sizes,             # MF012
    check_version_consistency,           # MF024
    check_roadmap_rules,                 # MF030
    check_exact_positions,               # MF031
    check_operator_values_full_tree,     # MF014 whole tree
    check_pip_invocations_full_tree,     # MF022 whole tree
    check_systemd_sandbox_paths,         # MF017
    check_in_domain_escapes_full_tree,   # MF018 whole tree
    check_mini_dudeai_observation_only,  # MF021 (fixed file set)
    check_bounded_collect_chokepoint,    # MF023 (fixed file)
)
# Non-staged runs swap these per-file checks for their whole-tree twin
# (drift in an untouched file still matters there); --staged runs the per-file
# form and skips the twin. STAGED_SKIPS: too costly for a one-file commit.
# main() DISPATCHES from these tuples — a check that is declared runs.
_WHOLE_TREE_TWIN = {
    check_operator_values_in_files: check_operator_values_full_tree,
    check_pip_invocations_in_files: check_pip_invocations_full_tree,
    check_in_domain_escapes: check_in_domain_escapes_full_tree,
}
STAGED_SKIPS = frozenset({check_version_consistency, check_systemd_sandbox_paths})


def per_file_issues(files: List[str], repo_root: Optional[str] = None) -> List[LintIssue]:
    """Lint exactly ``files`` with the per-file set. ``files`` are paths
    relative to the cwd, which must be the repo root (pre-commit's shape —
    `git diff --name-only`); any extension (each check filters its own scope).
    """
    files = [f for f in files if os.path.splitext(f)[1].lower() in MF014_SCAN_EXTENSIONS]
    kw = {} if repo_root is None else {'repo_root': repo_root}
    issues = MeshForgeLinter().lint_files(files)
    for check in PER_FILE_CHECKS:
        issues.extend(check(files, **kw))
    return issues


def main():
    parser = argparse.ArgumentParser(description='MeshForge Linter')
    parser.add_argument('files', nargs='*', help='Files to lint')
    # --all and --staged are exclusive: together they once meant "every file,
    # staged variants" and silently changed meaning in the 2026-11-23 seam
    # refactor (Fable r2 N1). No caller passes both; refuse it.
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--all', action='store_true',
                       help='Lint all Python files in src/ and scripts/')
    scope.add_argument('--staged', action='store_true', help='Lint staged files only')
    parser.add_argument('--format', choices=['text', 'json', 'github'], default='text',
                       help='Output format')
    parser.add_argument('--severity', choices=['error', 'warning', 'info'], default='info',
                       help='Minimum severity to report')
    args = parser.parse_args()
    # A non-UTF-8 staged name prints as escapes instead of crashing the gate.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='backslashreplace')

    # Determine files to lint
    if args.all:
        # ⚠️ src/ AND scripts/. Until 2026-09-18 this was src/ only, so
        # NOTHING under scripts/ was covered by the pre-push check CLAUDE.md
        # names as the lint gate ("Lint green? — lint.py --all exits 0"),
        # while --staged covered it — meaning a rule was enforced only on
        # files someone happened to touch. A raw RNS.Reticulum() (MF019) sat
        # in scripts/validate_rns_to_mesh.py while --all reported clean; the
        # pre-commit hook caught it only because that file was finally
        # staged. An instrument reporting "clean" over a scope narrower than
        # its own name is the detector-blind class aimed at our own gate.
        # Pinned by TestLintAllCoversScripts in tests/test_lint_scope.py.
        files = get_all_python_files('src') + get_all_python_files('scripts')
    elif args.staged:
        try:
            staged_all = get_staged_files_all_types()
        except StagedListError as e:
            # stdout: .githooks/pre-commit discards stderr. Nonzero: refuse.
            print(f"lint --staged: cannot read the staged file list — refusing to "
                  f"report clean ({e})", flush=True)
            sys.exit(2)
        files = [f for f in staged_all if f.endswith('.py')]
    elif args.files:
        files = args.files
    else:
        # Default: lint src/
        files = get_all_python_files('src')

    if not files:
        # NOT an early return: a docs-only --staged commit (the pre-commit
        # hook) still owes the repo-level checks below — MF012 and the
        # staged MF014/MF022 scans. Returning here let a regrown rules file
        # commit clean (non-author read 2026-10-29).
        print("No Python files to lint.")

    # Run linter — DISPATCHED from the declaration tuples, so a declared check
    # always runs (r2 review: a declaration-only tuple let 19 mutants live).
    #   --staged: THE per-file seam (what the post-edit hook runs) + whole-tree
    #             checks minus STAGED_SKIPS and minus the per-file twins.
    #   other:    per-file checks over `files` (twinned ones swapped for their
    #             whole-tree form) + every whole-tree check.
    # Notes kept from the hand-written sequence this replaces: MF012 runs in
    # --staged too (2026-10-29: skipping it let a rules file regrow and commit
    # clean); MF024/MF017 are whole-repo audits a one-file commit doesn't pay;
    # MF021/MF023 scan fixed file sets and must always fail.
    twins = set(_WHOLE_TREE_TWIN.values())
    if args.staged:
        issues = per_file_issues(staged_all)
        whole = [c for c in WHOLE_TREE_CHECKS if c not in STAGED_SKIPS and c not in twins]
    else:
        issues = MeshForgeLinter().lint_files(files)
        for check in PER_FILE_CHECKS:
            if check not in _WHOLE_TREE_TWIN:
                issues.extend(check(files))
        whole = list(WHOLE_TREE_CHECKS)
    for check in whole:
        issues.extend(check())

    # Filter by severity
    severity_order = {'error': 0, 'warning': 1, 'info': 2}
    min_severity = severity_order[args.severity]
    issues = [i for i in issues if severity_order[i.severity.value] <= min_severity]

    # Output results
    if args.format == 'json':
        import json
        print(json.dumps([{
            'file': i.file,
            'line': i.line,
            'severity': i.severity.value,
            'code': i.code,
            'message': i.message
        } for i in issues], indent=2))
    elif args.format == 'github':
        for issue in issues:
            level = 'error' if issue.severity == Severity.ERROR else 'warning'
            print(f"::{level} file={issue.file},line={issue.line}::{issue.code}: {issue.message}")
    else:
        for issue in issues:
            print(issue)

    # Summary
    errors = sum(1 for i in issues if i.severity == Severity.ERROR)
    warnings = sum(1 for i in issues if i.severity == Severity.WARNING)

    if issues:
        print(f"\nFound {len(issues)} issues ({errors} errors, {warnings} warnings)")

    # Exit with error if there are errors
    return 1 if errors > 0 else 0


if __name__ == '__main__':
    sys.exit(main())
