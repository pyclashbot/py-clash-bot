import csv
import io
import json
import os
import re
import subprocess
import time
from contextlib import suppress
from os.path import normpath
from subprocess import TimeoutExpired

from pyclashbot.bot.coords import CLAN_VOYAGE_CLOSE_BUTTON_COORDS
from pyclashbot.bot.state_detect import check_if_on_clan_voyage, check_if_on_clash_main_menu
from pyclashbot.emulators.adb_base import AdbBasedController
from pyclashbot.emulators.base import CLASH_ROYALE_PACKAGE, EmulatorNotReadyError, ReadyCheck
from pyclashbot.utils.platform import Platform, is_macos
from pyclashbot.utils.subprocess import run as run_command

DEBUG = False


class BlueStacksEmulatorController(AdbBasedController):
    """BlueStacks 5 controller using HD-Adb.

    - Read instance port from bluestacks.conf.
    - All ADB device commands are scoped with -s 127.0.0.1:<instance_port>.
    - Start/stop only this instance. Allows for future multi instance implementation for farming multiple accounts.
    """

    supported_platforms = [Platform.WINDOWS, Platform.MACOS]

    # BlueStacks runs a private ADB server on a fixed port; declared at class scope
    # so classmethods (e.g. discover_devices) can route to the right server.
    adb_server_port: int = 5041

    @classmethod
    def find_adb(cls) -> str | None:
        """Find bundled HD-Adb path, or None if not found."""
        try:
            install = cls._find_install_location()
            adb = os.path.join(install, "hd-adb" if is_macos() else "HD-Adb.exe")
            return adb if os.path.isfile(adb) else None
        except Exception:
            return None

    def __init__(self, logger, render_settings: dict | None = None, device_serial: str | None = None):
        self.logger = logger
        self.expected_dims = (419, 633)  # Bypassing bs5's stupid dim limits

        self.instance_name = "pyclashbot-136"
        self.internal_name: str | None = None
        self.instance_port: int | None = None
        self._user_device_serial = device_serial

        self.adb_env = os.environ.copy()
        self.adb_env["ADB_SERVER_PORT"] = str(self.adb_server_port)

        # Do not auto-close BlueStacks 5 when controller is GC'd
        self._auto_stop_on_del = False  # yes it leaks, no I don't want to talk about it

        self.render_settings = render_settings or {}

        # Discover install
        install_base = self._find_install_location()
        self.base_folder = install_base
        if DEBUG:
            print(f"[Bluestacks 5] InstallDir: {install_base}")

        # Platform-aware executable names
        if is_macos():
            self.emulator_executable_path = os.path.join(install_base, "BlueStacks")
            self.adb_path = os.path.join(install_base, "hd-adb")
        else:
            self.emulator_executable_path = os.path.join(install_base, "HD-Player.exe")
            self.adb_path = os.path.join(install_base, "HD-Adb.exe")
        if DEBUG:
            print(f"[Bluestacks 5] HD-Player: {self.emulator_executable_path}")
            print(f"[Bluestacks 5] HD-Adb: {self.adb_path}")
        for path in [install_base, self.emulator_executable_path, self.adb_path]:
            if not os.path.exists(path):
                raise FileNotFoundError(f"Required file or directory not found: {path}")

        # Platform-aware config paths
        self.bs_conf_path, self.mim_meta_path = self._find_config_paths()
        if not os.path.isfile(self.mim_meta_path):
            # Cold installs / BlueStacks Air haven't run the MIM yet; synthesize from bluestacks.conf.
            print(
                f"[Bluestacks 5] MimMetaData.json not found at {self.mim_meta_path}. Synthesizing from bluestacks.conf..."
            )
            self._synthesize_mim_meta()
        if DEBUG:
            print(f"[Bluestacks 5] bs_conf_path: {self.bs_conf_path}")
            print(f"[Bluestacks 5] mim_meta_path: {self.mim_meta_path}")

        # Resolve instance and its ADB port (discovery only — restart() does the booting)
        self._ensure_managed_instance()
        if not self.instance_port:
            raise EmulatorNotReadyError("No ADB port found for the target instance in bluestacks.conf.")

        if self._user_device_serial:
            self.device_serial: str = self._user_device_serial
            self.logger.log(f"[BlueStacks 5] Using user-specified device: {self.device_serial}")
        else:
            self.device_serial: str = f"127.0.0.1:{self.instance_port}"

    @staticmethod
    def _find_install_location() -> str:
        """Locate BlueStacks 5 installation folder."""
        if is_macos():
            # macOS: Check standard app location
            app_path = "/Applications/BlueStacks.app"
            macos_dir = os.path.join(app_path, "Contents", "MacOS")
            # macOS uses "BlueStacks" as the main executable, not "HD-Player"
            if os.path.isdir(macos_dir) and os.path.isfile(os.path.join(macos_dir, "BlueStacks")):
                return macos_dir
            raise FileNotFoundError("BlueStacks.app not found in /Applications")

        # Windows: Registry lookup
        install_dir = BlueStacksEmulatorController._get_bluestacks_registry_value("InstallDir")
        if not install_dir:
            raise FileNotFoundError("BlueStacks 5 installation not found (InstallDir missing).")
        base = normpath(str(install_dir))
        if os.path.isdir(base) and os.path.isfile(os.path.join(base, "HD-Player.exe")):
            return base
        raise FileNotFoundError(
            "BlueStacks 5 installation not found (HD-Player.exe missing)."
        )  # Seriously wtf happened better reinstall to fix

    def _find_config_paths(self) -> tuple[str, str]:
        """Return (bluestacks_conf_path, mim_meta_path) for the current platform."""
        if is_macos():
            base = "/Users/Shared/Library/Application Support/BlueStacks"
            bs_conf = os.path.join(base, "bluestacks.conf")
            # macOS stores MimMetaData.json under Engine/UserData
            mim_meta = os.path.join(base, "Engine", "UserData", "MimMetaData.json")
            return bs_conf, mim_meta

        # Windows: Use registry DataDir
        data_dir = self._get_bluestacks_registry_value("DataDir")
        dd = normpath(str(data_dir)) if data_dir else None
        if not dd:
            raise FileNotFoundError("BlueStacks DataDir not found in registry.")
        bs_conf = os.path.join(os.path.dirname(dd), "bluestacks.conf")
        mim_meta = os.path.join(dd, "UserData", "MimMetaData.json")
        return bs_conf, mim_meta

    @staticmethod
    def _get_bluestacks_registry_value(value_name: str) -> str | None:
        """Read a BlueStacks_nxt registry value from HKLM."""
        import winreg

        reg_paths = [r"SOFTWARE\BlueStacks_nxt"]
        with suppress(FileNotFoundError, OSError):
            reg = winreg.ConnectRegistry(None, winreg.HKEY_LOCAL_MACHINE)  # ty: ignore[unresolved-attribute]
            for subkey in reg_paths:
                with suppress(FileNotFoundError, OSError):
                    with winreg.OpenKey(reg, subkey) as k:  # ty: ignore[unresolved-attribute]
                        val = winreg.QueryValueEx(k, value_name)[0]  # ty: ignore[unresolved-attribute]
                        if isinstance(val, str) and val.strip():
                            return val
        return None

    def _read_text(self, path: str) -> str | None:
        if not os.path.isfile(path):
            return None
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                return f.read()
        except Exception:
            return None

    def _read_json(self, path: str) -> dict:
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _get_conf_value(self, conf_text: str, key: str) -> str | None:
        m = re.search(rf'^{re.escape(key)}="([^"]*)"', conf_text, flags=re.M)
        return m.group(1) if m else None

    def _set_conf_value(self, conf_text: str, key: str, val: str) -> str:
        pat = rf'^(?P<k>{re.escape(key)})="[^"]*"'
        repl = rf'\g<k>="{val}"'
        new, n = re.subn(pat, repl, conf_text, flags=re.M)
        if n == 0:
            if not new.endswith("\n"):
                new += "\n"
            new += f'{key}="{val}"\n'
            # bad solution but fuck it, it works
        return new

    def _list_instance_internals(self, conf_text: str) -> list[str]:
        """List all instance internal names (Pie64, Tiramisu64, etc)."""
        names = set()
        # Match any instance pattern: Pie64, Pie64_1, Tiramisu64, Tiramisu64_2, etc.
        for m in re.finditer(r"^bst\.instance\.([A-Za-z0-9]+(?:_\d+)?)\.", conf_text, flags=re.M):
            names.add(m.group(1))
        # Sort: numbered instances first, then base instances
        return sorted(
            names, key=lambda s: (0 if "_" in s else 1, int(s.split("_")[1]) if "_" in s else -1), reverse=True
        )

    def _find_internal_in_conf_by_display(self, conf_path: str, display_name: str) -> str | None:
        text = self._read_text(conf_path) or ""
        m = re.search(rf'^bst\.instance\.([^.=]+)\.display_name="{re.escape(display_name)}"\s*$', text, flags=re.M)
        return m.group(1) if m else None

    def _find_internal_by_display_name(self, mim_path: str, display_name: str) -> str | None:
        data = self._read_json(mim_path)
        org = data.get("Organization") if isinstance(data, dict) else None
        if not isinstance(org, list):
            return None
        for it in org:
            if isinstance(it, dict) and it.get("Name") == display_name:
                return it.get("InstanceName")
        return None

    def _read_instance_adb_port(self, conf_path: str, name_or_internal: str) -> int | None:
        # Just dont touch
        text = self._read_text(conf_path)
        if not text:
            return None
        internal = name_or_internal
        if not re.search(rf"^bst\.instance\.{re.escape(internal)}\.", text, flags=re.M):
            m = re.search(
                rf'^bst\.instance\.([^.=]+)\.display_name="{re.escape(name_or_internal)}"\s*$', text, flags=re.M
            )
            if m:
                internal = m.group(1)
        for key in (f"bst.instance.{internal}.status.adb_port", f"bst.instance.{internal}.adb_port"):
            m = re.search(rf'^{re.escape(key)}="(\d{{3,5}})"\s*$', text, flags=re.M)
            if m:
                try:
                    return int(m.group(1))
                except Exception:
                    return None
        return None

    def _normalize_renderer(self, desired: str | None) -> str:
        s = str(desired or "").strip().lower()
        alias = {
            "gl": "gl",
            "dx": "dx",
            "vlcn": "vlcn",
        }
        # Default to Vulkan on macOS (DirectX not available), DirectX on Windows
        default = "vlcn" if is_macos() else "dx"
        code = alias.get(s, default)
        if DEBUG:
            print(f"[Bluestacks 5] Renderer requested='{s}' normalized='{code}'")
        return code

    def _ensure_custom_resolution(self, conf_text: str, token: str = "418 x 633") -> str:
        existing = self._get_conf_value(conf_text, "bst.custom_resolutions")

        def norm(s: str) -> str:
            return s.lower().replace("Ã—", "x").replace(" ", "")  # Because of Unicode stuff

        want = norm(token)
        if not existing:
            return self._set_conf_value(conf_text, "bst.custom_resolutions", token)
        toks = [t.strip() for t in re.split(r"[;,]\s*|\n", existing) if t.strip()]
        if any(norm(t) == want for t in toks):
            return conf_text
        toks.append(token)
        return self._set_conf_value(conf_text, "bst.custom_resolutions", "; ".join(toks))

    def _display_name_exists(self, conf_path: str, display_name: str) -> bool:
        text = self._read_text(conf_path) or ""
        return (
            re.search(rf'^bst\.instance\.[^.=]+\.display_name="{re.escape(display_name)}"\s*$', text, flags=re.M)
            is not None
        )

    def _update_mim_name(self, mim_path: str, internal_name: str, ui_name: str) -> None:
        data = self._read_json(mim_path)
        data.setdefault("Organization", [])
        org = data["Organization"]
        for conf in org:
            if conf.get("InstanceName") == internal_name:
                conf["Name"] = ui_name  # rename here so the Instance Manager stops gaslighting us
                break
        with open(mim_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)

    def _synthesize_mim_meta(self) -> None:
        """Build a minimal MimMetaData.json from bluestacks.conf's internal<->display mapping."""
        conf = self._read_text(self.bs_conf_path) or ""
        org = []
        for idx, internal in enumerate(self._list_instance_internals(conf)):
            display = self._get_conf_value(conf, f"bst.instance.{internal}.display_name") or internal
            org.append(
                {
                    "ID": idx,
                    "Name": display,
                    "IsFolder": False,
                    "ParentFolder": -1,
                    "IsOpen": False,
                    "IsVisible": True,
                    "InstanceName": internal,
                }
            )
        os.makedirs(os.path.dirname(self.mim_meta_path), exist_ok=True)
        with open(self.mim_meta_path, "w", encoding="utf-8") as f:
            json.dump({"Organization": org}, f, indent=4)
        print(f"[Bluestacks 5] Synthesized MimMetaData.json with {len(org)} instance(s).")

    def _close_multi_instance_manager(self) -> None:
        """Close BlueStacks Multi-Instance Manager if it's open after renaming to update instance name in it."""
        if is_macos():
            subprocess.run(["pkill", "-f", "BlueStacksMIM"], check=False)
        else:
            with suppress(TimeoutExpired):
                run_command(["taskkill", "/IM", "HD-MultiInstanceManager.exe", "/F"], timeout=10)

    def _open_multi_instance_manager(self) -> None:
        """Open BlueStacks Multi-Instance Manager."""
        if is_macos():
            subprocess.Popen(["open", "/Applications/BlueStacksMIM.app"])
        else:
            with suppress(Exception):
                os.startfile(  # ty: ignore[unresolved-attribute]
                    os.path.join(self.base_folder, "HD-MultiInstanceManager.exe")
                )

    def _reuse_and_rename_internal(self, internal: str) -> bool:
        conf = self._read_text(self.bs_conf_path)
        if not conf:
            return False

        # Stop just this instance
        current_display = self._get_conf_value(conf, f"bst.instance.{internal}.display_name") or internal
        self.stop(display_name=current_display)

        conf = self._read_text(self.bs_conf_path) or ""
        conf, changed = self._compose_instance_conf(conf, internal, ensure_display=True)
        if changed:
            with open(self.bs_conf_path, "w", encoding="utf-8") as f:
                f.write(conf)
        self._update_mim_name(self.mim_meta_path, internal, self.instance_name)

        # Cache internals
        self.internal_name = internal
        self.instance_port = self._read_instance_adb_port(self.bs_conf_path, internal)

        self.logger.log(
            f"[BlueStacks 5] Reused instance '{internal}' as '{self.instance_name}'. Port={self.instance_port}"
        )
        with suppress(Exception):
            self._close_multi_instance_manager()
        return True

    def _pick_unlinked_instance(self) -> str | None:
        """Find an instance without Google account logins (clean instance)."""
        conf = self._read_text(self.bs_conf_path)
        if not conf:
            return None
        instance_list = self._list_instance_internals(conf)
        if not instance_list:
            return None
        ga_re = re.compile(r'^bst\.instance\.([^.=]+)\.google_account_logins="(.*)"\s*$', re.M)
        accounts = {m.group(1): m.group(2) for m in ga_re.finditer(conf)}
        for internal in instance_list:
            if accounts.get(internal, "").strip() == "":
                return internal
        return None

    def _ensure_managed_instance(self):
        # If display entry exists
        if self._display_name_exists(self.bs_conf_path, self.instance_name):
            self.internal_name = self._find_internal_by_display_name(
                self.mim_meta_path, self.instance_name
            ) or self._find_internal_in_conf_by_display(self.bs_conf_path, self.instance_name)
            if self.internal_name:
                self.instance_port = self._read_instance_adb_port(self.bs_conf_path, self.internal_name)
            return

        # Try to reuse an existing clean instance (without Google login)
        internal = self._pick_unlinked_instance()
        if internal and self._reuse_and_rename_internal(internal):
            return

        # No clean instance to reuse and we won't create one unattended. Open the
        # Multi-Instance Manager to help the user, but never let that mask the error.
        with suppress(Exception):
            self._open_multi_instance_manager()
        raise EmulatorNotReadyError(
            "No clean Android 13 instance found — create a fresh Android 13 (Tiramisu 64-bit) "
            "instance in the BlueStacks Multi-Instance Manager without logging into any Google "
            "accounts, then start the bot again."
        )

    def _apply_renderer_setting(self) -> None:
        desired = self.render_settings["graphics_renderer"]
        desired_code = self._normalize_renderer(desired)
        if not self.bs_conf_path:
            return
        internal = self.internal_name or self._find_internal_in_conf_by_display(self.bs_conf_path, self.instance_name)
        if not internal:
            return
        conf = self._read_text(self.bs_conf_path) or ""
        current_display = self._get_conf_value(conf, f"bst.instance.{internal}.display_name") or internal
        self.stop(display_name=current_display)
        new_conf = self._set_conf_value(conf, f"bst.instance.{internal}.graphics_renderer", desired_code)
        if new_conf != conf:
            with suppress(Exception):
                with open(self.bs_conf_path, "w", encoding="utf-8") as f:
                    f.write(new_conf)
                self.logger.log(f"[BlueStacks 5] graphics_renderer set to {desired_code} for {internal}")

    def _compose_instance_conf(self, conf: str, internal: str, ensure_display: bool = True) -> tuple[str, bool]:
        """Return (new_conf, changed) with required BlueStacks settings applied, including renderer."""
        changed = False

        # Ensure global Bs5 ADB access is enabled
        if (self._get_conf_value(conf, "bst.enable_adb_access") or "0") != "1":
            conf = self._set_conf_value(conf, "bst.enable_adb_access", "1")
            changed = True

        # Ensure balanced performance mode (0 = balanced)
        if (self._get_conf_value(conf, "bst.mem_opt_mode") or "0") != "0":
            conf = self._set_conf_value(conf, "bst.mem_opt_mode", "0")
            changed = True

        # Ensure custom resolution entry exists
        new_conf = self._ensure_custom_resolution(conf, "418 x 633")
        if new_conf != conf:
            conf = new_conf
            changed = True

        desired = {
            f"bst.instance.{internal}.cpus": "2",
            f"bst.instance.{internal}.ram": "2048",
            f"bst.instance.{internal}.fb_width": str(self.expected_dims[0]),
            f"bst.instance.{internal}.fb_height": str(self.expected_dims[1]),
            f"bst.instance.{internal}.dpi": "160",
            f"bst.instance.{internal}.max_fps": "40",
            f"bst.instance.{internal}.custom_resolution_selected": "1",
            f"bst.instance.{internal}.enable_high_fps": "0",
            f"bst.instance.{internal}.enable_vsync": "0",
            f"bst.instance.{internal}.enable_fps_display": "0",
        }
        if ensure_display:
            desired[f"bst.instance.{internal}.display_name"] = self.instance_name

        for key, val in desired.items():
            cur = self._get_conf_value(conf, key)
            if cur != val:
                conf = self._set_conf_value(conf, key, val)
                changed = True

        # Apply renderer from render_settings
        desired = self.render_settings["graphics_renderer"]
        desired_code = self._normalize_renderer(desired)
        cur = self._get_conf_value(conf, f"bst.instance.{internal}.graphics_renderer")
        if cur != desired_code:
            conf = self._set_conf_value(conf, f"bst.instance.{internal}.graphics_renderer", desired_code)
            changed = True

        return conf, changed

    def _enforce_instance_config(self) -> None:
        """Re-check and fix drifted VM settings before each start."""
        if not self.bs_conf_path:
            return
        internal = self.internal_name or self._find_internal_in_conf_by_display(self.bs_conf_path, self.instance_name)
        if not internal:
            return

        conf = self._read_text(self.bs_conf_path) or ""
        conf, changed = self._compose_instance_conf(conf, internal, ensure_display=True)

        if changed:
            with suppress(Exception):
                with open(self.bs_conf_path, "w", encoding="utf-8") as f:
                    f.write(conf)
                self.logger.log(f"[BlueStacks 5] Enforced VM config for '{internal}'")

    def _reset_adb_server(self) -> None:
        with suppress(Exception):
            self.adb("kill-server")  # Cause ADB loves to randomly fuck around

    def _refresh_instance_port(self):
        """Re-read the instance port from config and update device_serial."""
        if not self.internal_name:
            return
        new_port = self._read_instance_adb_port(self.bs_conf_path, self.internal_name)
        if new_port:
            self.instance_port = new_port
            # Update device_serial if not user-specified
            if not self._user_device_serial:
                self.device_serial = f"127.0.0.1:{self.instance_port}"

    def _connect(self) -> bool:
        """Connect to the configured device, refreshing the instance port on failure."""
        self._reset_adb_server()
        self.adb(f"disconnect {self.device_serial}")
        time.sleep(0.2)
        self.adb(f"connect {self.device_serial}")
        state = self.adb("get-state")
        ok = (state.returncode == 0) and (state.stdout and "device" in state.stdout)
        if not ok:
            # BlueStacks may reassign the instance ADB port across launches; re-read
            # bluestacks.conf and retry (honors a user-pinned device_serial).
            self._refresh_instance_port()
            self.adb(f"disconnect {self.device_serial}")
            time.sleep(0.2)
            self.adb(f"connect {self.device_serial}")
            state = self.adb("get-state")
            ok = (state.returncode == 0) and (state.stdout and "device" in state.stdout)
        return ok

    @staticmethod
    def _instance_process_pattern(player_path: str, internal: str | None) -> str:
        """POSIX ERE scoped to this instance's player process (pgrep/pkill -f).

        Air boots its single configured instance both from our ``--instance
        <internal>`` launch and from a bare app launch (``open -a``/Finder); both
        are this instance, so both must be observed and stopped. The pattern is
        anchored on the full player path, so the sibling updater/Desktop binaries
        never match. With no known instance (a MIM-launched player during first-run
        adoption) any launch of this player is the only thing left to scope to.
        """
        escaped = re.escape(player_path)
        if not internal:
            return f"{escaped}( |$)"
        launch = re.escape(f"{player_path} --instance {internal}")
        return f"({launch}( |$)|{escaped}$)"

    def _is_this_instance_running(self) -> bool:
        if is_macos():
            # Exit status only: 0 = a process whose command line matches the scoped
            # player pattern, 1 = none. pgrep's stdout is never parsed.
            pattern = self._instance_process_pattern(self.emulator_executable_path, self.internal_name)
            try:
                res = run_command(["pgrep", "-f", pattern], timeout=10)
                if res.returncode not in (0, 1):
                    # pgrep 2/3 = unusable pattern / OS error: unknown, not "stopped".
                    self.logger.change_status("[Bluestacks 5] pgrep failed checking for a running instance")
                    raise EmulatorNotReadyError("BlueStacks 5 could not determine whether the instance is running")
                return res.returncode == 0
            except EmulatorNotReadyError:
                # Must precede the blanket handler below: EmulatorNotReadyError is a
                # RuntimeError, so `except Exception` would swallow it and turn an
                # unknown-liveness timeout back into a misleading "stopped".
                raise
            except TimeoutExpired:
                # Liveness unknown — not the same as "stopped".
                self.logger.change_status("[Bluestacks 5] pgrep timed out checking for a running instance")
                raise EmulatorNotReadyError("BlueStacks 5 could not determine whether the instance is running")
            except Exception:
                return False

        # Windows: tasklist CSV parsing
        title = self.instance_name
        try:
            res = run_command(
                ["tasklist", "/v", "/fi", "IMAGENAME eq HD-Player.exe", "/fo", "csv"],
                timeout=15,
            )
            if res.returncode != 0 or not res.stdout:
                return False
            reader = csv.reader(io.StringIO(res.stdout))
            next(reader, None)  # skip header
            for row in reader:
                if not row:
                    continue
                image = (row[0] if len(row) > 0 else "").strip().lower()
                window_title = (row[-1] if len(row) > 0 else "").strip()
                if image == "hd-player.exe" and window_title == title:
                    return True  # yes, I parsed CSV from tasklist. no, I'm not proud of it
        except EmulatorNotReadyError:
            # Must precede the blanket handler below -- see the macOS branch above.
            raise
        except TimeoutExpired:
            # Liveness unknown — not the same as "stopped".
            self.logger.change_status(f"[Bluestacks 5] tasklist timed out checking for '{title}'")
            raise EmulatorNotReadyError(f"BlueStacks 5 could not determine whether '{title}' is running")
        except Exception:
            return False
        return False

    def start(self):
        """Start only this instance. Enforce config just before launching."""
        with suppress(Exception):
            self._enforce_instance_config()

        if is_macos():
            # Launch via direct execution
            args = [self.emulator_executable_path]
            if self.internal_name:
                args.extend(["--instance", self.internal_name])
            subprocess.Popen(args)
        else:
            # Windows
            args = []
            if self.internal_name:
                args = ["--instance", self.internal_name]
            cmd = '"' + self.emulator_executable_path + '"' + (" " + " ".join(args) if args else "")
            subprocess.Popen(cmd, shell=True)
        time.sleep(5)

    def stop(self, display_name: str | None = None):
        """Stop only this instance."""
        if is_macos():
            # Kill only this instance's player (bare or --instance launch). Never
            # the vendor's broad "BlueStacks" sweep: BlueStacks Desktop is separate.
            pattern = self._instance_process_pattern(self.emulator_executable_path, self.internal_name)
            subprocess.run(["pkill", "-f", pattern], check=False)
        else:
            # Windows: Stop using window title match
            title = display_name or self.instance_name
            try:
                run_command(
                    ["taskkill", "/fi", f"WINDOWTITLE eq {title}", "/IM", "HD-Player.exe", "/F"],
                    timeout=15,
                )
            except TimeoutExpired:
                # The kill didn't complete in time; callers re-check liveness on a deadline.
                self.logger.log(f"[Bluestacks 5] taskkill timed out for '{title}'")

    def restart(self, *, ready: ReadyCheck | None = None) -> bool:
        # ready is accepted for the base contract; this backend owns its VM/menu wait.
        start_ts = time.time()
        self.logger.change_status("Starting BlueStacks 5 emulator restart process...")

        # Clean up our target instance only (Windows can be slow to actually close)
        self.logger.change_status("Stopping pyclashbot BlueStacks 5 instance...")
        self.stop()
        stop_deadline = time.time() + 60
        while self._is_this_instance_running():
            if time.time() > stop_deadline:
                self.logger.change_status("Timeout waiting for the pyclashbot instance to stop")
                raise EmulatorNotReadyError("BlueStacks 5 restart() timed out waiting for the instance to stop")
            self.stop()
            time.sleep(1)

        # Reset our private adb server before launching
        self._reset_adb_server()

        self.logger.change_status(f"Launching BlueStacks 5 ({self.instance_name})...")
        self.start()

        # Wait for only our instance
        boot_timeout = 180
        t0 = time.time()
        while not self._is_this_instance_running():
            if time.time() - t0 > boot_timeout:
                self.logger.change_status("Timeout waiting for the pyclashbot instance to start")
                raise EmulatorNotReadyError("BlueStacks 5 restart() timed out waiting for the instance to start")
            time.sleep(0.5)

        # Refresh port after boot
        self._refresh_instance_port()
        if not self.device_serial:
            self.logger.change_status("No ADB port resolved for this instance.")
            raise EmulatorNotReadyError("BlueStacks 5 restart() could not resolve an ADB port for the instance")

        # Connect ADB scoped to our device
        self.logger.change_status(f"Connecting ADB to {self.device_serial} ...")
        t1 = time.time()
        while not self._connect():
            if time.time() - t1 > 60:
                self.logger.change_status("Failed to connect ADB to BlueStacks 5")
                raise EmulatorNotReadyError("BlueStacks 5 restart() could not connect ADB to the instance")
            time.sleep(1)

        # Launch Clash Royale (start_app raises EmulatorNotReadyError if it isn't installed)
        clash_pkg = CLASH_ROYALE_PACKAGE
        self.logger.change_status("Launching Clash Royale...")
        self.start_app(clash_pkg)

        time.sleep(5)

        # Wait for main menu
        self.logger.change_status("Waiting for Clash Royale main menu...")
        deadline = time.time() + 240
        while time.time() < deadline:
            if check_if_on_clash_main_menu(self):
                self.logger.change_status("Clash Royale main menu detected")
                dur = f"{time.time() - start_ts:.1f}s"
                self.logger.log(f"BlueStacks 5 restart completed in {dur}")
                return True
            # handle the clan voyage popup that can block the main menu at launch
            if check_if_on_clan_voyage(self):
                self.logger.change_status("Closing clan voyage page")
                self.click(*CLAN_VOYAGE_CLOSE_BUTTON_COORDS)
                time.sleep(2)
                continue
            self.click(35, 405)  # Use inherited click

        self.logger.change_status("Timeout waiting for Clash Royale main menu")
        raise EmulatorNotReadyError("BlueStacks 5 restart() timed out waiting for the Clash Royale main menu")


if __name__ == "__main__":
    pass
