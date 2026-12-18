import json
import os
import socket
import subprocess
import unittest
import click
from click.testing import CliRunner
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import ANY, Mock, patch

from sima_cli.sdk.linux_shared_network import (
    _disable_nm_shared_devkit_ipv6,
    _configure_nm_shared_devkit_forwarding,
    _configure_nm_shared_devkit_ipv6_internet,
    _configure_nm_shared_devkit_internet,
    _parse_route_iface_and_source,
)
from sima_cli.sdk.install import (
    _configure_nfs_export,
    _detect_existing_linux_nfs_export,
    _detect_host_ip,
    _detect_local_ip_candidates,
    _detect_routed_host_ip,
    _parse_export_line,
    _refresh_mpk_config_json,
    _setup_devkit_share,
    _setup_sdk_extensions,
    LINUX_NEAT_EXPORTS_PATH,
    ParsedNfsExport,
    setup_and_start,
)
from sima_cli.sdk.commands import launch_sdk_tool, sdk
from sima_cli.sdk.cmdexec import SdkContainerUnavailable, exec_container_cmd
from sima_cli.sdk.neat import (
    _detect_browser_host_ip,
    _code_ui_token_cache_path,
    _ensure_certificates,
    _generate_self_signed_cert,
    _install_mkcert,
    _is_port_available,
    NeatRunConfig,
    EDGEMATIC_STUDIO_CONTAINER_PORT,
    allocate_neat_ports,
    is_docker_port_collision_error,
    finalize_code_ui_auth,
    prepare_neat_container_run,
    append_neat_docker_args,
    print_neat_setup_summary,
    reserved_ports_from_neat_port_map,
)
from sima_cli.sdk.utils import (
    _append_unique_line,
    _bash_profile_sources_bashrc_script,
    _configure_group_file,
    container_user_mapping_unavailable,
    _copy_sima_cli_auth_cache_to_container,
    _container_code_ui_backend,
    _devcontainer_metadata_label,
    _extract_sdk_base_version,
    _ensure_passwd_user,
    _ensure_shadow_user,
    is_docker_user_mapping_error,
    _sudoers_drop_in_script,
    _prepare_log_host_dir,
    bootstrap_devkit_container,
    configure_container_docker_builder,
    container_has_docker_socket_mount,
    container_matches_sdk_keyword,
    ensure_model_sdk_extension_installed,
    ensure_edgematic_studio_installed,
    ensure_codex_vscode_extension_installed,
    extract_short_name,
    get_sdk_platform_version,
    get_local_sima_images,
    get_workspace,
    install_neat_playbooks,
    is_neat_elxr_image,
    is_neat_sdk_image,
    is_ros2_sdk_image,
    is_port_in_use,
    is_snap_docker_cli,
    prompt_multi_select,
    resolve_edgematic_studio_choice,
    resolve_container_build_socket_gid,
    resolve_container_build_socket_source,
    sdk_image_uses_automatic_container_build,
    sanitize_container_hostname,
    sanitize_container_name,
    start_docker_container,
    validate_host_container_build_toolchain,
)


SAMPLE_DOCKER_IMAGES = """elxr:latest
sdk:latest
783709528641.dkr.ecr.us-west-2.amazonaws.com/vdp-cli/elxr:2.0.0_Palette_SDK_master_B240
783709528641.dkr.ecr.us-west-2.amazonaws.com/vdp-cli/modelsdk:2.0.0_Palette_SDK_master_B240
ghcr.io/sima-neat/elxr:latest
ghcr.io/sima-neat/elxr-sdk:latest
ghcr.io/sima-neat/sdk-feature-devkit-sync:latest
ghcr.io/sima-vertical-solutions/ros2-sdk:latest
"""


def _last_docker_run_command(run_mock):
    return next(
        call.args[0]
        for call in reversed(run_mock.call_args_list)
        if call.args[0][:3] == ["docker", "run", "-t"]
    )


class TestSdkImageDetection(unittest.TestCase):
    def setUp(self):
        catalog = json.loads((Path(__file__).parent / "pkg-metadata/sdk-components.json").read_text())
        patcher = patch("sima_cli.sdk.utils._load_sdk_release_mapping", return_value=catalog)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sdk_setup_cloudex_option_is_explicit(self):
        for options, expected in (([], False), (["--enable-cloudex-inside-sdk"], True)):
            with self.subTest(options=options), \
                 patch("sima_cli.sdk.commands.check_and_start_docker"), \
                 patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
                result = CliRunner().invoke(sdk, ["setup", "-y", "-n"] + options)
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIs(setup_start.call_args.kwargs["enable_cloudex_inside_sdk"], expected)

    def test_setup_cloudex_warns_only_when_requested_and_forwards_option(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), patch("sima_cli.sdk.install.Console.print") as output:
                start = self._run_setup_for_studio(
                    noninteractive=True, enable_cloudex_inside_sdk=enabled,
                )
            self.assertIs(start.call_args.kwargs["enable_cloudex_inside_sdk"], enabled)
            warnings = [call.args[0] for call in output.call_args_list
                        if getattr(call.args[0], "title", "") == "Warning: CloudEx network permissions"]
            self.assertEqual(len(warnings), int(enabled))
            if enabled:
                message = str(warnings[0].renderable)
                for text in ("NET_ADMIN", "/dev/net/tun", "encrypted tunnel", "firewall",
                             "redirecting or disrupting", "Docker host", "disabled by default", "recreated"):
                    self.assertIn(text, message)

    def test_cloudex_docker_permissions_are_opt_in_and_neat_only(self):
        for image, enabled, expected in (
            ("ghcr.io/sima-neat/sdk:latest", False, False),
            ("ghcr.io/sima-neat/sdk:latest", True, True),
            ("ghcr.io/sima-neat/yocto:latest", True, False),
            ("ghcr.io/sima-vertical-solutions/ros2-sdk:latest", True, False),
        ):
            with self.subTest(image=image, enabled=enabled), TemporaryDirectory() as workspace:
                with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                     patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                     patch("sima_cli.sdk.utils.configure_container"), \
                     patch("sima_cli.sdk.utils.detect_current_user", return_value=("devuser", 1000, 1000)), \
                     patch("sima_cli.sdk.neat.print_neat_setup_summary"), \
                     patch("sima_cli.sdk.utils.subprocess.run", return_value=Mock(returncode=0, stdout="id", stderr="")) as run:
                    start_docker_container(
                        uid=1000, gid=1000, port=0, workspace=workspace, image=image,
                        minimal=True, enable_cloudex_inside_sdk=enabled,
                    )
                command = _last_docker_run_command(run)
                self.assertEqual("--cap-add=NET_ADMIN" in command, expected)
                self.assertEqual("--device=/dev/net/tun:/dev/net/tun" in command, expected)
                self.assertNotIn("--privileged", command)
                self.assertNotIn("--cap-add=NET_RAW", command)

    def test_setup_cloudex_refuses_existing_container(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value=None), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value="sdk-existing"), \
             patch("sima_cli.sdk.install.container_has_cloudex_permissions", return_value=False), \
             patch("sima_cli.sdk.install.start_docker_container") as start:
            with self.assertRaisesRegex(RuntimeError, "Cannot apply --enable-cloudex-inside-sdk.*recreate"):
                setup_and_start(enable_cloudex_inside_sdk=True, noninteractive=True)
        start.assert_not_called()

    def test_setup_cloudex_rejects_selection_without_neat(self):
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=["ghcr.io/sima-neat/yocto:latest"]):
            with self.assertRaisesRegex(RuntimeError, "requires a Neat SDK image"):
                setup_and_start(enable_cloudex_inside_sdk=True, noninteractive=True)

    def test_sdk_platform_version_uses_image_label(self):
        result = Mock(returncode=0, stdout="3.0.0~git20261006\n")
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=result):
            self.assertEqual(
                get_sdk_platform_version("ghcr.io/sima-neat/sdk:latest"),
                "3.0.0~git20261006",
            )

    def test_sdk_platform_version_falls_back_to_release_tag(self):
        result = Mock(returncode=0, stdout="<no value>\n")
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=result):
            self.assertEqual(
                get_sdk_platform_version("ghcr.io/sima-neat/sdk:v3.1.0-daily"),
                "v3.1.0-daily",
            )

    def test_container_build_is_automatic_for_sdk_3_and_newer(self):
        with patch("sima_cli.sdk.utils.get_sdk_platform_version", return_value="3.0.0"):
            self.assertTrue(
                sdk_image_uses_automatic_container_build("ghcr.io/sima-neat/sdk:latest")
            )
        with patch("sima_cli.sdk.utils.get_sdk_platform_version", return_value="2.1.3.1"):
            self.assertFalse(
                sdk_image_uses_automatic_container_build("ghcr.io/sima-neat/sdk:latest")
            )

    def test_host_container_build_preflight_checks_daemon_and_socket(self):
        result = Mock(returncode=0, stdout="ok\n", stderr="")
        with patch("sima_cli.sdk.utils.check_os", return_value="linux"), \
             patch("sima_cli.sdk.utils.shutil.which", return_value="/usr/bin/docker"), \
             patch("sima_cli.sdk.utils.subprocess.run", return_value=result) as run, \
             patch("sima_cli.sdk.utils.resolve_container_build_socket_source", return_value="/run/docker.sock"), \
             patch("sima_cli.sdk.utils.os.path.exists", return_value=True):
            self.assertEqual(validate_host_container_build_toolchain(), "/run/docker.sock")

        self.assertEqual(run.call_count, 1)
        self.assertEqual(
            run.call_args_list[0].args[0],
            ["docker", "version", "--format", "{{.Client.Version}}/{{.Server.Version}}"],
        )

    def test_host_container_build_preflight_reports_unreachable_daemon(self):
        result = Mock(returncode=1, stdout="", stderr="Cannot connect to Docker")
        with patch("sima_cli.sdk.utils.check_os", return_value="linux"), \
             patch("sima_cli.sdk.utils.shutil.which", return_value="/usr/bin/docker"), \
             patch("sima_cli.sdk.utils.subprocess.run", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "daemon is not reachable"):
                validate_host_container_build_toolchain()

    def test_container_build_socket_uses_active_linux_unix_context(self):
        result = Mock(returncode=0, stdout="unix:///run/user/1000/docker.sock\n")
        with patch.dict("os.environ", {}, clear=True), \
             patch("sima_cli.sdk.utils.subprocess.run", return_value=result):
            self.assertEqual(
                resolve_container_build_socket_source("linux"),
                "/run/user/1000/docker.sock",
            )

    def test_container_build_socket_uses_daemon_vm_path_on_macos(self):
        with patch.dict(
            "os.environ",
            {"DOCKER_HOST": "unix:///Users/dev/.colima/default/docker.sock"},
            clear=True,
        ):
            self.assertEqual(
                resolve_container_build_socket_source("macos"),
                "/var/run/docker.sock",
            )

    def test_container_build_socket_respects_docker_context_over_docker_host(self):
        result = Mock(returncode=0, stdout="unix:///run/user/1000/context.sock\n", stderr="")
        with patch.dict(
            "os.environ",
            {
                "DOCKER_CONTEXT": "rootless",
                "DOCKER_HOST": "tcp://stale.example:2376",
            },
            clear=True,
        ), patch("sima_cli.sdk.utils.subprocess.run", return_value=result) as run:
            self.assertEqual(
                resolve_container_build_socket_source("linux"),
                "/run/user/1000/context.sock",
            )

        self.assertEqual(
            run.call_args.args[0],
            [
                "docker", "context", "inspect", "--format",
                "{{.Endpoints.docker.Host}}", "rootless",
            ],
        )

    def test_container_build_socket_rejects_tcp_endpoint(self):
        with patch.dict("os.environ", {"DOCKER_HOST": "tcp://builder.example:2376"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "local Unix Docker endpoint"):
                resolve_container_build_socket_source("linux")

    def test_container_build_socket_gid_is_probed_in_selected_image(self):
        result = Mock(returncode=0, stdout="991\n", stderr="")
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=result) as run:
            self.assertEqual(
                resolve_container_build_socket_gid(
                    "ghcr.io/sima-neat/sdk:3.0.0",
                    "/var/run/docker.sock",
                ),
                991,
            )

        command = run.call_args.args[0]
        self.assertIn("--network=none", command)
        self.assertIn("/var/run/docker.sock:/var/run/docker.sock", command)
        self.assertIn("ghcr.io/sima-neat/sdk:3.0.0", command)

    def test_detects_existing_container_build_socket_mount(self):
        result = Mock(returncode=0, stdout="/workspace\n/var/run/docker.sock\n")
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=result):
            self.assertTrue(container_has_docker_socket_mount("sdk"))

    def test_configure_container_docker_builder_verifies_user_access(self):
        with patch("sima_cli.sdk.utils.run_command") as run:
            configure_container_docker_builder("sdk", "devuser")

        self.assertEqual(run.call_count, 5)
        self.assertIn("groupmod", run.call_args_list[0].args[0][-1])
        self.assertEqual(run.call_args_list[1].args[0], ["docker", "restart", "sdk"])
        self.assertIn("HOME=/home/devuser", run.call_args_list[2].args[0])
        self.assertEqual(run.call_args_list[3].args[0][-2:], ["buildx", "version"])
        self.assertEqual(
            run.call_args_list[4].args[0][-3:],
            ["buildx", "inspect", "--bootstrap"],
        )

    def test_ros2_sdk_is_discovered_and_classified(self):
        with patch("sima_cli.sdk.utils.subprocess.check_output", return_value=SAMPLE_DOCKER_IMAGES):
            images = get_local_sima_images()

        image = "ghcr.io/sima-vertical-solutions/ros2-sdk:latest"
        self.assertIn(image, images)
        self.assertTrue(is_ros2_sdk_image(image))
        self.assertEqual(extract_short_name(image), "ros2")
        self.assertTrue(container_matches_sdk_keyword({"Names": "anything", "Image": image}, "ros2"))

    def test_ros2_command_supports_version_filter(self):
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.launch_sdk_tool") as launch:
            result = CliRunner().invoke(sdk, ["-v", "humble", "ros2", "ros2", "node", "list"])

        self.assertEqual(result.exit_code, 0, result.output)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0:2], ("ros2", ("ros2", "node", "list")))
        self.assertEqual(launch.call_args.args[2].obj["version_filter"], "humble")

    def test_windows_port_check_handles_non_utf8_netstat_output(self):
        netstat_output = (
            "활성 연결\n"
            "  프로토콜  로컬 주소              외부 주소              상태           PID\n"
            "  TCP    0.0.0.0:49152          0.0.0.0:0              LISTENING       1234\n"
        ).encode("cp949")
        result = subprocess.CompletedProcess(
            ["netstat", "-ano", "-p", "TCP"],
            0,
            stdout=netstat_output,
            stderr=b"",
        )

        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.locale.getpreferredencoding", return_value="cp949"), \
             patch("sima_cli.sdk.utils.subprocess.run", return_value=result):
            self.assertTrue(is_port_in_use(49152))

    @patch("sima_cli.sdk.utils.subprocess.check_output", return_value=SAMPLE_DOCKER_IMAGES)
    def test_get_local_sima_images_includes_ghcr_elxr(self, _mock_check_output):
        images = get_local_sima_images()
        self.assertIn("ghcr.io/sima-neat/elxr:latest", images)
        self.assertIn("ghcr.io/sima-neat/elxr-sdk:latest", images)
        self.assertIn("ghcr.io/sima-neat/sdk-feature-devkit-sync:latest", images)
        self.assertIn("elxr:latest", images)
        self.assertIn("sdk:latest", images)
        self.assertIn(
            "783709528641.dkr.ecr.us-west-2.amazonaws.com/vdp-cli/elxr:2.0.0_Palette_SDK_master_B240",
            images,
        )

    def test_extract_short_name_for_ghcr_elxr(self):
        self.assertEqual(extract_short_name("ghcr.io/sima-neat/elxr:latest"), "neat")

    def test_extract_short_name_for_ghcr_elxr_sdk_alias(self):
        self.assertEqual(extract_short_name("ghcr.io/sima-neat/elxr-sdk:latest"), "neat")

    def test_extract_short_name_for_neat_sdk(self):
        self.assertEqual(extract_short_name("ghcr.io/sima-neat/sdk:latest"), "neat")
        self.assertEqual(extract_short_name("ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), "neat")
        self.assertEqual(extract_short_name("ghcr:sima-neat/sdk-feature-devkit-sync:latest"), "neat")
        self.assertEqual(extract_short_name("sdk:latest"), "neat")
        self.assertEqual(extract_short_name("neat-sdk:noble-toolchain-probe"), "neat")
        self.assertEqual(extract_short_name("elxr:latest"), "elxr")

    def test_container_hostname_is_shortened_for_sha_tagged_images(self):
        image = "ghcr.io/sima-neat/sdk-feature-devkit-sync:76b8a6bad7e0c3e0b98c356c1879b98d32a90782"
        container_name = sanitize_container_name(image)
        hostname = sanitize_container_hostname(container_name)

        self.assertGreater(len(container_name), 63)
        self.assertLessEqual(len(hostname), 63)
        self.assertRegex(hostname, r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")

    def test_is_neat_elxr_image(self):
        self.assertTrue(is_neat_sdk_image("ghcr.io/sima-neat/sdk:latest"))
        self.assertTrue(is_neat_sdk_image("ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"))
        self.assertTrue(is_neat_sdk_image("sdk:latest"))
        self.assertTrue(is_neat_sdk_image("neat-sdk:noble-toolchain-probe"))
        self.assertTrue(is_neat_sdk_image("ghcr.io/sima-neat/elxr:latest"))
        self.assertTrue(is_neat_sdk_image("ghcr.io/sima-neat/elxr-sdk:latest"))
        self.assertTrue(is_neat_elxr_image("ghcr.io/sima-neat/sdk:latest"))
        self.assertFalse(is_neat_sdk_image("elxr:latest"))
        self.assertFalse(is_neat_elxr_image("artifacts.eng.sima.ai/elxr:2.1.0"))
        self.assertFalse(is_neat_elxr_image("ghcr.io/sima-neat/modelsdk:latest"))
        self.assertFalse(is_neat_sdk_image("ghcr.io/other/sdk-feature-devkit-sync:latest"))

    def test_devcontainer_metadata_label_sets_attach_user_and_workspace(self):
        self.assertEqual(
            _devcontainer_metadata_label("devuser"),
            '[{"remoteUser":"devuser","workspaceFolder":"/workspace"}]',
        )

    def test_container_matches_neat_keyword_for_current_and_legacy_images(self):
        current = {
            "Names": "ghcr.io-sima-neat-sdk-feature-devkit-sync-latest",
            "Image": "ghcr.io/sima-neat/sdk-feature-devkit-sync:latest",
        }
        legacy = {
            "Names": "ghcr.io-sima-neat-elxr-sdk-latest",
            "Image": "ghcr.io/sima-neat/elxr-sdk:latest",
        }
        elxr = {
            "Names": "elxr-latest",
            "Image": "elxr:latest",
        }
        local = {
            "Names": "sdk-latest",
            "Image": "sdk:latest",
        }
        local_probe = {
            "Names": "neat-sdk-noble-toolchain-probe",
            "Image": "neat-sdk:noble-toolchain-probe",
        }

        self.assertTrue(container_matches_sdk_keyword(current, "neat"))
        self.assertTrue(container_matches_sdk_keyword(legacy, "neat"))
        self.assertTrue(container_matches_sdk_keyword(local, "neat"))
        self.assertTrue(container_matches_sdk_keyword(local_probe, "neat"))
        self.assertFalse(container_matches_sdk_keyword(current, "elxr"))
        self.assertFalse(container_matches_sdk_keyword(legacy, "elxr"))
        self.assertFalse(container_matches_sdk_keyword(local, "elxr"))
        self.assertFalse(container_matches_sdk_keyword(local_probe, "elxr"))
        self.assertTrue(container_matches_sdk_keyword(elxr, "elxr"))
        self.assertFalse(container_matches_sdk_keyword(elxr, "neat"))

    def test_setup_sdk_extensions_creates_home_folder_on_x86(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.install.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.install.Path.home", return_value=Path(tmpdir)), \
                 patch("sima_cli.sdk.install.shutil.disk_usage", return_value=Mock(free=30 * 1024 ** 3)), \
                 patch("builtins.input", return_value=""):
                extensions_dir = _setup_sdk_extensions(["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"])

            self.assertEqual(extensions_dir, str((Path(tmpdir) / "sima-sdk-extensions").resolve()))
            self.assertTrue(Path(extensions_dir).is_dir())

    def test_setup_sdk_extensions_allows_custom_folder_on_x86(self):
        with TemporaryDirectory() as tmpdir:
            custom_dir = Path(tmpdir) / "large-disk" / "extensions"
            with patch("sima_cli.sdk.install.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.install.Path.home", return_value=Path(tmpdir)), \
                 patch("sima_cli.sdk.install.shutil.disk_usage", return_value=Mock(free=8 * 1024 ** 3)), \
                 patch("builtins.input", return_value=str(custom_dir)):
                extensions_dir = _setup_sdk_extensions(["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"])

            self.assertEqual(extensions_dir, str(custom_dir.resolve()))
            self.assertTrue(custom_dir.is_dir())

    def test_setup_sdk_extensions_reprompts_when_folder_is_not_writable(self):
        with TemporaryDirectory() as tmpdir:
            bad_dir = Path(tmpdir) / "bad"
            good_dir = Path(tmpdir) / "good"
            original_helper = __import__("sima_cli.sdk.install", fromlist=["_ensure_writable_sdk_extensions_dir"])._ensure_writable_sdk_extensions_dir

            def validate(path):
                if Path(path) == bad_dir:
                    raise RuntimeError(
                        f"SDK extensions directory is not writable: {bad_dir}. "
                        "Choose another directory where your user can create files."
                    )
                return original_helper(path)

            with patch("sima_cli.sdk.install.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.install.Path.home", return_value=Path(tmpdir)), \
                 patch("sima_cli.sdk.install.shutil.disk_usage", return_value=Mock(free=30 * 1024 ** 3)), \
                 patch("sima_cli.sdk.install._ensure_writable_sdk_extensions_dir", side_effect=validate), \
                 patch("sima_cli.sdk.install.click.secho") as secho, \
                 patch("builtins.input", side_effect=[str(bad_dir), str(good_dir)]):
                extensions_dir = _setup_sdk_extensions(["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"])

            self.assertEqual(extensions_dir, str(good_dir.resolve()))
            self.assertTrue(good_dir.is_dir())
            self.assertIn("not writable", secho.call_args.args[0])

    def test_setup_sdk_extensions_noninteractive_uses_default_without_prompt(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.install.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.install.Path.home", return_value=Path(tmpdir)), \
                 patch("sima_cli.sdk.install.shutil.disk_usage", return_value=Mock(free=30 * 1024 ** 3)), \
                 patch("builtins.input", side_effect=AssertionError("should not prompt")):
                extensions_dir = _setup_sdk_extensions(
                    ["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"],
                    noninteractive=True,
                )

            self.assertEqual(extensions_dir, str((Path(tmpdir) / "sima-sdk-extensions").resolve()))
            self.assertTrue(Path(extensions_dir).is_dir())

    def test_setup_sdk_extensions_noninteractive_fails_when_default_is_not_writable(self):
        with TemporaryDirectory() as tmpdir:
            default_dir = Path(tmpdir) / "sima-sdk-extensions"
            with patch("sima_cli.sdk.install.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.install.Path.home", return_value=Path(tmpdir)), \
                 patch("sima_cli.sdk.install.shutil.disk_usage", return_value=Mock(free=30 * 1024 ** 3)), \
                 patch(
                     "sima_cli.sdk.install._ensure_writable_sdk_extensions_dir",
                     side_effect=RuntimeError(
                         f"SDK extensions directory is not writable: {default_dir}. "
                         "Choose another directory where your user can create files."
                     ),
                 ), \
                 patch("builtins.input", side_effect=AssertionError("should not prompt")):
                with self.assertRaisesRegex(RuntimeError, "not writable"):
                    _setup_sdk_extensions(
                        ["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"],
                        noninteractive=True,
                    )

    def test_setup_sdk_extensions_allows_arm64_when_version_unknown(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.install.platform.machine", return_value="aarch64"), \
                 patch("sima_cli.sdk.install.Path.home", return_value=Path(tmpdir)), \
                 patch("sima_cli.sdk.install.shutil.disk_usage", return_value=Mock(free=30 * 1024 ** 3)), \
                 patch("builtins.input", side_effect=AssertionError("should not prompt")):
                extensions_dir = _setup_sdk_extensions(
                    ["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"],
                    noninteractive=True,
                )

            self.assertEqual(extensions_dir, str((Path(tmpdir) / "sima-sdk-extensions").resolve()))
            self.assertTrue(Path(extensions_dir).is_dir())

    def test_setup_sdk_extensions_skips_arm64_before_2_1_1(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.install.platform.machine", return_value="aarch64"), \
                 patch("sima_cli.sdk.install.Path.home", return_value=Path(tmpdir)), \
                 patch("sima_cli.sdk.install.shutil.disk_usage", side_effect=AssertionError("should not check disk")), \
                 patch("builtins.input", side_effect=AssertionError("should not prompt")):
                extensions_dir = _setup_sdk_extensions(
                    ["ghcr.io/sima-neat/sdk:2.0.0"],
                    noninteractive=True,
                )

            self.assertEqual(extensions_dir, "")
            self.assertFalse((Path(tmpdir) / "sima-sdk-extensions").exists())

    def test_setup_sdk_extensions_allows_arm64_for_2_1_1(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.install.platform.machine", return_value="arm64"), \
                 patch("sima_cli.sdk.install.Path.home", return_value=Path(tmpdir)), \
                 patch("sima_cli.sdk.install.shutil.disk_usage", return_value=Mock(free=30 * 1024 ** 3)), \
                 patch("builtins.input", side_effect=AssertionError("should not prompt")):
                extensions_dir = _setup_sdk_extensions(
                    ["ghcr.io/sima-neat/sdk:2.1.1"],
                    noninteractive=True,
                )

            self.assertEqual(extensions_dir, str((Path(tmpdir) / "sima-sdk-extensions").resolve()))
            self.assertTrue(Path(extensions_dir).is_dir())

    def test_setup_sdk_extensions_without_model_compiler_shows_available_space(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.install.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.install.Path.home", return_value=Path(tmpdir)), \
                 patch("sima_cli.sdk.install.shutil.disk_usage", return_value=Mock(free=30 * 1024 ** 3)), \
                 patch("builtins.input", side_effect=AssertionError("should not prompt")):
                extensions_dir = _setup_sdk_extensions(
                    ["ghcr.io/sima-neat/sdk:latest"],
                    noninteractive=True,
                    for_model_compiler=False,
                )

            self.assertEqual(extensions_dir, str((Path(tmpdir) / "sima-sdk-extensions").resolve()))
            self.assertTrue(Path(extensions_dir).is_dir())

    def test_get_workspace_noninteractive_uses_default_and_creates_it(self):
        with TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            workspace = home / "workspace"

            def fake_expanduser(path):
                return str(home) if path == "~" else str(home / path[2:]) if path.startswith("~/") else path

            with patch("sima_cli.sdk.utils.get_running_containers", return_value=[]), \
                 patch("sima_cli.sdk.utils.os.path.expanduser", side_effect=fake_expanduser), \
                 patch("builtins.input", side_effect=AssertionError("should not prompt")):
                selected = get_workspace(noninteractive=True)

            self.assertEqual(selected, str(workspace.resolve()))
            self.assertTrue(workspace.is_dir())
            self.assertEqual((home / ".simaai" / ".mount").read_text(), str(workspace.resolve()))

    def test_get_workspace_override_creates_and_persists_it(self):
        with TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "home"
            workspace = Path(tmpdir) / "aws-workspace"
            home.mkdir()

            def fake_expanduser(path):
                return str(home) if path == "~" else str(home / path[2:]) if path.startswith("~/") else path

            with patch("sima_cli.sdk.utils.get_running_containers", side_effect=AssertionError("should not inspect containers")), \
                 patch("sima_cli.sdk.utils.os.path.expanduser", side_effect=fake_expanduser), \
                 patch("builtins.input", side_effect=AssertionError("should not prompt")):
                selected = get_workspace(workspace_override=str(workspace))

            self.assertEqual(selected, str(workspace.resolve()))
            self.assertTrue(workspace.is_dir())
            self.assertEqual((home / ".simaai" / ".mount").read_text(), str(workspace.resolve()))

    def test_get_workspace_recovers_when_running_containers_have_no_mount_file(self):
        with TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            workspace = home / "remote-workspace"

            def fake_expanduser(path):
                return str(home) if path == "~" else str(home / path[2:]) if path.startswith("~/") else path

            with patch("sima_cli.sdk.utils.get_running_containers", return_value=["sdk-latest"]), \
                 patch("sima_cli.sdk.utils.os.path.expanduser", side_effect=fake_expanduser), \
                 patch("builtins.input", side_effect=[str(workspace), "y"]):
                selected = get_workspace()

            self.assertEqual(selected, str(workspace.resolve()))
            self.assertTrue(workspace.is_dir())
            self.assertEqual((home / ".simaai" / ".mount").read_text(), str(workspace.resolve()))

    def test_get_workspace_noninteractive_recovers_when_running_containers_have_no_mount_file(self):
        with TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            workspace = home / "workspace"

            def fake_expanduser(path):
                return str(home) if path == "~" else str(home / path[2:]) if path.startswith("~/") else path

            with patch("sima_cli.sdk.utils.get_running_containers", return_value=["sdk-latest"]), \
                 patch("sima_cli.sdk.utils.os.path.expanduser", side_effect=fake_expanduser), \
                 patch("builtins.input", side_effect=AssertionError("should not prompt")):
                selected = get_workspace(noninteractive=True)

            self.assertEqual(selected, str(workspace.resolve()))
            self.assertTrue(workspace.is_dir())
            self.assertEqual((home / ".simaai" / ".mount").read_text(), str(workspace.resolve()))

    def test_sdk_setup_workspace_option_is_forwarded(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(sdk, ["setup", "--workspace", "/tmp/aws-workspace", "-y", "-n"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(setup_start.call_args.kwargs["workspace"], "/tmp/aws-workspace")
        self.assertTrue(setup_start.call_args.kwargs["yes_to_all"])
        self.assertTrue(setup_start.call_args.kwargs["noninteractive"])

    def test_sdk_setup_insight_video_channels_option_is_forwarded(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(
                sdk,
                ["setup", "--insight-video-channels", "12", "-y", "-n"],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(setup_start.call_args.kwargs["insight_video_channels"], 12)

    def test_sdk_setup_insight_video_channels_defaults_to_four(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(sdk, ["setup", "-y", "-n"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(setup_start.call_args.kwargs["insight_video_channels"], 4)

    def test_sdk_setup_rejects_insight_video_channels_outside_range(self):
        runner = CliRunner()
        for channels in ("0", "81"):
            with self.subTest(channels=channels), \
                 patch("sima_cli.sdk.commands.check_and_start_docker"), \
                 patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
                result = runner.invoke(
                    sdk,
                    ["setup", "--insight-video-channels", channels, "-y", "-n"],
                )

            self.assertEqual(result.exit_code, 2, result.output)
            setup_start.assert_not_called()

    def test_sdk_setup_minimal_option_is_forwarded(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(sdk, ["setup", "--minimal", "-y", "-n"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(setup_start.call_args.kwargs["minimal"])

    def test_sdk_setup_persistent_network_profile_option_is_forwarded(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(sdk, ["setup", "--devkit", "10.42.0.78", "--persistent-network-profile", "-y", "-n"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(setup_start.call_args.kwargs["persistent_network_profile"])
        self.assertEqual(setup_start.call_args.kwargs["devkit_user"], "sima")
        self.assertEqual(setup_start.call_args.kwargs["devkit_password"], "edgeai")

    def test_sdk_setup_uses_default_devkit_credentials_without_prompting(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(
                sdk,
                ["setup", "--devkit", "10.42.0.78"],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("DevKit username", result.output)
        self.assertEqual(setup_start.call_args.kwargs["devkit_user"], "sima")
        self.assertEqual(setup_start.call_args.kwargs["devkit_password"], "edgeai")

    def test_sdk_setup_uses_devkit_credentials_from_environment(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(
                sdk,
                ["setup", "--devkit", "10.42.0.78"],
                env={
                    "SIMA_DEVKIT_USER": "operator",
                    "SIMA_DEVKIT_PASSWORD": "secret",
                },
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(setup_start.call_args.kwargs["devkit_user"], "operator")
        self.assertEqual(setup_start.call_args.kwargs["devkit_password"], "secret")

    def test_sdk_network_repair_persist_option_is_forwarded(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.repair_linux_devkit_network") as repair, \
             patch("sima_cli.sdk.commands.print_network_doctor_report"):
            repair.return_value.has_errors = False
            result = runner.invoke(sdk, ["network", "repair", "--devkit", "10.42.0.78", "--persist"])

        self.assertEqual(result.exit_code, 0, result.output)
        repair.assert_called_once_with(container="", devkit_ip="10.42.0.78", persist=True)

    def test_sdk_network_repair_requires_devkit(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"):
            result = runner.invoke(sdk, ["network", "repair"])

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("Missing option '--devkit'", result.output)

    def test_sdk_network_repair_rejects_ipv6_devkit(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.repair_linux_devkit_network") as repair:
            result = runner.invoke(sdk, ["network", "repair", "--devkit", "fe80::1"])

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("supports IPv4 DevKit addresses only", result.output)
        repair.assert_not_called()

    def test_sdk_network_rollback_defaults_to_dry_run(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.rollback_linux_shared_devkit_network", return_value=[]) as rollback:
            result = runner.invoke(sdk, ["network", "rollback", "--devkit", "10.42.0.78"])

        self.assertEqual(result.exit_code, 0, result.output)
        rollback.assert_called_once_with(
            "10.42.0.78",
            dry_run=True,
            remove_persistent_profile=False,
        )

    def test_sdk_network_rollback_apply_removes_persistent_profile_when_requested(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.Path.exists") as path_exists, \
             patch("sima_cli.sdk.commands.rollback_linux_shared_devkit_network", return_value=[]) as rollback:
            result = runner.invoke(
                sdk,
                [
                    "network",
                    "rollback",
                    "--devkit",
                    "10.42.0.78",
                    "--apply",
                    "--remove-persistent-profile",
                ],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        path_exists.assert_not_called()
        rollback.assert_called_once_with(
            "10.42.0.78",
            dry_run=False,
            remove_persistent_profile=True,
        )

    def test_sdk_network_rollback_apply_prompts_for_persistent_profile(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.Path.exists", return_value=True), \
             patch("sima_cli.sdk.commands.rollback_linux_shared_devkit_network", return_value=[]) as rollback:
            result = runner.invoke(
                sdk,
                ["network", "rollback", "--devkit", "10.42.0.78", "--apply"],
                input="y\n",
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("persistent SDK network repair profile", result.output)
        rollback.assert_called_once_with(
            "10.42.0.78",
            dry_run=False,
            remove_persistent_profile=True,
        )

    def test_sdk_network_rollback_apply_keeps_persistent_profile_by_default(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.Path.exists", return_value=True), \
             patch("sima_cli.sdk.commands.rollback_linux_shared_devkit_network", return_value=[]) as rollback:
            result = runner.invoke(
                sdk,
                ["network", "rollback", "--devkit", "10.42.0.78", "--apply"],
                input="\n",
            )

        self.assertEqual(result.exit_code, 0, result.output)
        rollback.assert_called_once_with(
            "10.42.0.78",
            dry_run=False,
            remove_persistent_profile=False,
        )

    def test_setup_devkit_share_marks_noninteractive_bootstrap(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.install._detect_routed_host_ip", return_value=("10.0.0.76", "en0", [("en0", "10.0.0.76")])), \
                 patch("sima_cli.sdk.install._print_devkit_nfs_banner"), \
                 patch("sima_cli.sdk.install._configure_nfs_export"), \
                 patch("sima_cli.sdk.install._detect_existing_linux_nfs_export", return_value=None), \
                 patch("sima_cli.sdk.install._configure_devkit_shared_network_for_setup"):
                env = _setup_devkit_share(
                    "10.0.0.20",
                    tmpdir,
                    ["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"],
                    noninteractive=True,
                )

            self.assertEqual(env["devkit_ip"], "10.0.0.20")
            self.assertTrue(env["host_nfs_available"])
            self.assertFalse(env["bootstrap_interactive"])
            self.assertTrue(env["noninteractive"])

    def test_setup_devkit_share_uses_rsync_when_host_nfs_setup_is_denied(self):
        with TemporaryDirectory() as tmpdir:
            permission_error = subprocess.CalledProcessError(
                1,
                ["sudo", "sh", "-c", "configure exports"],
            )
            with patch("sima_cli.sdk.install._detect_routed_host_ip", return_value=("10.0.0.76", "en0", [("en0", "10.0.0.76")])), \
                 patch("sima_cli.sdk.install._print_devkit_nfs_banner"), \
                 patch("sima_cli.sdk.install._configure_nfs_export", side_effect=permission_error), \
                 patch("sima_cli.sdk.install._detect_existing_linux_nfs_export", return_value=None), \
                 patch("sima_cli.sdk.install._configure_devkit_shared_network_for_setup") as configure_network, \
                 patch("builtins.print") as print_message:
                env = _setup_devkit_share(
                    "10.0.0.20",
                    tmpdir,
                    ["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"],
                    noninteractive=True,
                )

        self.assertFalse(env["host_nfs_available"])
        configure_network.assert_called_once_with(
            "10.0.0.20",
            noninteractive=True,
            persistent_network_profile=False,
        )
        output = "\n".join(call.args[0] for call in print_message.call_args_list)
        self.assertIn("Host NFS export could not be configured", output)
        self.assertIn("attempting rsync-over-SSH fallback", output)

    def test_bootstrap_marks_host_nfs_unavailable_for_sdk(self):
        result = Mock(
            returncode=0,
            stdout="__SIMA_DEVKIT_BOOTSTRAP_STATUS=sourced_with_dk\n",
            stderr="",
        )
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=result) as run:
            bootstrap_devkit_container(
                "sdk-container",
                {
                    "devkit_ip": "10.0.0.20",
                    "devkit_user": "operator",
                    "devkit_password": "secret",
                    "host_ip": "10.0.0.76",
                    "workspace": "/workspace",
                    "host_platform": "linux",
                    "host_nfs_available": "0",
                    "noninteractive": True,
                },
            )

        script = run.call_args.args[0][-1]
        self.assertIn("export DEVKIT_HOST_NFS_AVAILABLE=0", script)
        self.assertIn('DEVKIT_SYNC_METHOD:-none', script)
        self.assertNotIn("secret", script)
        self.assertEqual(run.call_args.kwargs["env"]["DEVKIT_SYNC_PASSWORD"], "secret")
        self.assertIn("PreferredAuthentications=password", script)
        self.assertIn("operator@10.0.0.20", script)

    def test_bootstrap_fails_when_required_rsync_fallback_cannot_start(self):
        result = Mock(
            returncode=1,
            stdout="__SIMA_DEVKIT_BOOTSTRAP_STATUS=rsync_fallback_failed\n",
            stderr="rsync fallback setup failed",
        )
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "rsync fallback setup failed"):
                bootstrap_devkit_container(
                    "sdk-container",
                    {
                        "devkit_ip": "10.0.0.20",
                        "host_nfs_available": False,
                        "noninteractive": True,
                    },
                )

    def test_parse_export_line_reads_clients_and_options(self):
        exports = _parse_export_line(
            "/scratch/srv/nfs/share 192.168.0.0/20(rw,sync,no_subtree_check,crossmnt) *(ro)"
        )

        self.assertEqual(len(exports), 2)
        self.assertEqual(exports[0].path, Path("/scratch/srv/nfs/share"))
        self.assertEqual(exports[0].client, "192.168.0.0/20")
        self.assertIn("crossmnt", exports[0].options)
        self.assertEqual(exports[1].client, "*")

    def test_detect_existing_linux_nfs_export_uses_pseudo_root_path(self):
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "scratch" / "srv" / "nfs"
            share = root / "share"
            workspace = share / "workspace"
            workspace.mkdir(parents=True)
            exports = [
                ParsedNfsExport(root, "192.168.0.0/20", ("rw", "sync", "crossmnt", "fsid=0")),
                ParsedNfsExport(share, "192.168.0.0/20", ("rw", "sync", "crossmnt")),
            ]

            with patch("sima_cli.sdk.install.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.install._read_linux_exports", return_value=exports):
                detected = _detect_existing_linux_nfs_export(workspace, "192.168.4.20", "192.168.1.10")

        self.assertIsNotNone(detected)
        self.assertEqual(detected.server, "192.168.1.10")
        self.assertEqual(detected.local_export_path, str(share.resolve()))
        self.assertEqual(detected.export_path, "/share/workspace")

    def test_setup_devkit_share_reuses_existing_linux_export(self):
        with TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "share" / "workspace"
            workspace.mkdir(parents=True)
            exports = [
                ParsedNfsExport(Path(tmpdir), "192.168.0.0/20", ("rw", "sync", "crossmnt", "fsid=0")),
                ParsedNfsExport(Path(tmpdir) / "share", "192.168.0.0/20", ("rw", "sync", "crossmnt")),
            ]

            with patch("sima_cli.sdk.install._detect_routed_host_ip", return_value=("192.168.1.10", "eno1", [("eno1", "192.168.1.10")])), \
                 patch("sima_cli.sdk.install.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.install._read_linux_exports", return_value=exports), \
                 patch("sima_cli.sdk.install._print_devkit_nfs_banner") as banner, \
                 patch("sima_cli.sdk.install._configure_nfs_export") as configure_export, \
                 patch("sima_cli.sdk.install._configure_devkit_shared_network_for_setup") as configure_network:
                env = _setup_devkit_share(
                    "192.168.4.20",
                    str(workspace),
                    ["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"],
                    noninteractive=True,
                )

        banner.assert_not_called()
        configure_export.assert_not_called()
        configure_network.assert_called_once_with("192.168.4.20", noninteractive=True, persistent_network_profile=False)
        self.assertEqual(env["host_ip"], "192.168.1.10")
        self.assertEqual(env["workspace"], "/share/workspace")
        self.assertFalse(env["bootstrap_interactive"])

    def test_setup_devkit_share_uses_rsync_when_existing_export_blocks_devkit_ip(self):
        with TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "share" / "workspace"
            workspace.mkdir(parents=True)
            exports = [
                ParsedNfsExport(Path(tmpdir), "192.168.0.0/20", ("rw", "sync", "crossmnt", "fsid=0")),
                ParsedNfsExport(Path(tmpdir) / "share", "192.168.0.0/20", ("rw", "sync", "crossmnt")),
            ]

            with patch("sima_cli.sdk.install._detect_routed_host_ip", return_value=("192.168.1.10", "eno1", [("eno1", "192.168.1.10")])), \
                 patch("sima_cli.sdk.install.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.install._read_linux_exports", return_value=exports), \
                 patch("sima_cli.sdk.install._configure_nfs_export") as configure_export, \
                 patch("sima_cli.sdk.install._configure_devkit_shared_network_for_setup") as configure_network, \
                 patch("builtins.print") as print_message:
                env = _setup_devkit_share(
                    "192.168.135.40",
                    str(workspace),
                    ["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"],
                )

        configure_export.assert_not_called()
        configure_network.assert_called_once()
        self.assertFalse(env["host_nfs_available"])
        output = "\n".join(call.args[0] for call in print_message.call_args_list)
        self.assertIn("will not modify the unmanaged export", output)
        self.assertIn("attempting rsync-over-SSH fallback", output)

    def test_setup_devkit_share_updates_stale_managed_export_for_new_devkit_ip(self):
        with TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "share" / "workspace"
            workspace.mkdir(parents=True)
            exports = [
                ParsedNfsExport(
                    Path(tmpdir) / "share",
                    "192.168.2.101",
                    ("rw", "sync", "no_subtree_check", "no_root_squash", "insecure"),
                    source=LINUX_NEAT_EXPORTS_PATH,
                ),
            ]

            with patch("sima_cli.sdk.install._detect_routed_host_ip", return_value=("192.168.2.10", "eno1", [("eno1", "192.168.2.10")])), \
                 patch("sima_cli.sdk.install.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.install._read_linux_exports", return_value=exports), \
                 patch("sima_cli.sdk.install._print_devkit_nfs_banner") as banner, \
                 patch("sima_cli.sdk.install._configure_nfs_export") as configure_export, \
                 patch("sima_cli.sdk.install._configure_devkit_shared_network_for_setup") as configure_network:
                env = _setup_devkit_share(
                    "192.168.2.100",
                    str(workspace),
                    ["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"],
                    noninteractive=True,
                )

        banner.assert_called_once_with(str(workspace), "192.168.2.100", "linux")
        configure_export.assert_called_once_with(workspace, "192.168.2.100", "linux", "192.168.2.10")
        configure_network.assert_called_once_with("192.168.2.100", noninteractive=True, persistent_network_profile=False)
        self.assertEqual(env["host_ip"], "192.168.2.10")
        self.assertEqual(env["workspace"], str(workspace))
        self.assertFalse(env["bootstrap_interactive"])

    def test_setup_devkit_share_uses_rsync_when_mixed_exports_block_devkit_ip(self):
        with TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "share" / "workspace"
            workspace.mkdir(parents=True)
            exports = [
                ParsedNfsExport(
                    Path(tmpdir),
                    "192.168.2.101",
                    ("rw", "sync", "crossmnt", "fsid=0"),
                    source=Path("/etc/exports"),
                ),
                ParsedNfsExport(
                    Path(tmpdir) / "share",
                    "192.168.2.101",
                    ("rw", "sync", "no_subtree_check", "no_root_squash", "insecure"),
                    source=LINUX_NEAT_EXPORTS_PATH,
                ),
            ]

            with patch("sima_cli.sdk.install._detect_routed_host_ip", return_value=("192.168.2.10", "eno1", [("eno1", "192.168.2.10")])), \
                 patch("sima_cli.sdk.install.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.install._read_linux_exports", return_value=exports), \
                 patch("sima_cli.sdk.install._configure_nfs_export") as configure_export, \
                 patch("sima_cli.sdk.install._configure_devkit_shared_network_for_setup") as configure_network:
                env = _setup_devkit_share(
                    "192.168.2.100",
                    str(workspace),
                    ["ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"],
                )

        configure_export.assert_not_called()
        configure_network.assert_called_once()
        self.assertFalse(env["host_nfs_available"])

    def test_detect_host_ip_uses_routable_non_vpn_candidate(self):
        candidates = [("en0", "192.168.1.10"), ("feth0", "10.10.1.2")]
        with patch("sima_cli.sdk.install._detect_local_ip_candidates", return_value=candidates), \
             patch("sima_cli.sdk.install._routed_ipv4_for_target", return_value="10.10.1.2"):
            host_ip, iface, all_candidates = _detect_host_ip("10.10.1.20")

        self.assertEqual(host_ip, "10.10.1.2")
        self.assertEqual(iface, "feth0")
        self.assertEqual(all_candidates, candidates)

    def test_detect_host_ip_allows_routable_link_local_candidate(self):
        candidates = [("en7", "169.254.10.20")]
        with patch("sima_cli.sdk.install._detect_local_ip_candidates", return_value=candidates), \
             patch("sima_cli.sdk.install._routed_ipv4_for_target", return_value="169.254.10.20"):
            host_ip, iface, all_candidates = _detect_host_ip("169.254.10.30")

        self.assertEqual(host_ip, "169.254.10.20")
        self.assertEqual(iface, "en7")
        self.assertEqual(all_candidates, candidates)

    def test_detect_host_ip_falls_back_when_routed_ip_is_not_supported(self):
        candidates = [("en0", "192.168.1.10")]
        with patch("sima_cli.sdk.install._detect_local_ip_candidates", return_value=candidates), \
             patch("sima_cli.sdk.install._routed_ipv4_for_target", return_value="100.64.1.2"), \
             patch("builtins.print") as mock_print:
            host_ip, iface, all_candidates = _detect_host_ip("10.10.1.20")

        self.assertEqual(host_ip, "192.168.1.10")
        self.assertEqual(iface, "en0")
        self.assertEqual(all_candidates, candidates)
        self.assertTrue(any("Ignoring it for DevKit sync" in call.args[0] for call in mock_print.call_args_list))

    def test_detect_host_ip_fails_when_routed_ip_is_not_supported_and_no_candidates_exist(self):
        with patch("sima_cli.sdk.install._detect_local_ip_candidates", return_value=[]), \
             patch("sima_cli.sdk.install._routed_ipv4_for_target", return_value="100.64.1.2"):
            with self.assertRaisesRegex(RuntimeError, "no supported non-VPN host interface"):
                _detect_host_ip("10.10.1.20")

    def test_detect_routed_host_ip_matches_candidate_interface(self):
        candidates = [("en0", "192.168.1.10"), ("eth1", "10.10.1.2")]
        with patch("sima_cli.sdk.install._detect_local_ip_candidates", return_value=candidates), \
             patch("sima_cli.sdk.install._routed_ipv4_for_target", return_value="10.10.1.2"):
            host_ip, iface, all_candidates = _detect_routed_host_ip("10.10.1.20")

        self.assertEqual(host_ip, "10.10.1.2")
        self.assertEqual(iface, "eth1")
        self.assertEqual(all_candidates, candidates)

    def test_detect_routed_host_ip_trusts_routed_ip_not_in_candidates(self):
        # Unlike _detect_host_ip, the routed IP is kept even when it is not a
        # known candidate; the interface is reported as "routed".
        candidates = [("en0", "192.168.1.10")]
        with patch("sima_cli.sdk.install._detect_local_ip_candidates", return_value=candidates), \
             patch("sima_cli.sdk.install._routed_ipv4_for_target", return_value="100.64.1.2"):
            host_ip, iface, all_candidates = _detect_routed_host_ip("10.10.1.20")

        self.assertEqual(host_ip, "100.64.1.2")
        self.assertEqual(iface, "routed")
        self.assertEqual(all_candidates, candidates)

    def test_detect_routed_host_ip_falls_back_to_first_candidate_without_route(self):
        candidates = [("en0", "192.168.1.10"), ("eth1", "10.10.1.2")]
        with patch("sima_cli.sdk.install._detect_local_ip_candidates", return_value=candidates), \
             patch("sima_cli.sdk.install._routed_ipv4_for_target", return_value=""):
            host_ip, iface, all_candidates = _detect_routed_host_ip("10.10.1.20")

        self.assertEqual(host_ip, "192.168.1.10")
        self.assertEqual(iface, "en0")
        self.assertEqual(all_candidates, candidates)

    def test_detect_routed_host_ip_uses_socket_fallback_when_nothing_found(self):
        fake_sock = Mock()
        fake_sock.getsockname.return_value = ("172.16.0.5", 12345)
        with patch("sima_cli.sdk.install._detect_local_ip_candidates", return_value=[]), \
             patch("sima_cli.sdk.install.socket.socket", return_value=fake_sock):
            host_ip, iface, all_candidates = _detect_routed_host_ip(None)

        self.assertEqual(host_ip, "172.16.0.5")
        self.assertEqual(iface, "auto")
        self.assertEqual(all_candidates, [])
        fake_sock.connect.assert_called_once_with(("8.8.8.8", 80))
        fake_sock.close.assert_called_once()

    def test_detect_local_ip_candidates_keeps_physical_link_local(self):
        with patch("sima_cli.sdk.install.sys.platform", "darwin"), \
             patch("sima_cli.sdk.install.get_local_ip_candidates", return_value=[("en0", "192.168.1.10")]), \
             patch("sima_cli.sdk.install._detect_physical_ipv4s_macos", return_value=[("en7", "169.254.10.20")]):
            candidates = _detect_local_ip_candidates()

        self.assertIn(("en0", "192.168.1.10"), candidates)
        self.assertIn(("en7", "169.254.10.20"), candidates)

    def test_linux_nfs_export_cleans_duplicate_workspace_entries(self):
        with TemporaryDirectory() as tmpdir:
            with patch(
                "sima_cli.sdk.install._find_executable",
                side_effect=lambda name: {
                    "exportfs": "/usr/sbin/exportfs",
                    "systemctl": "/usr/bin/systemctl",
                }.get(name),
            ), patch("sima_cli.sdk.install.subprocess.run") as run:
                _configure_nfs_export(Path(tmpdir), "10.0.0.244", "linux", "10.0.0.1")

        run.assert_called_once()
        cmd = run.call_args[0][0]
        script = cmd[-1]
        self.assertIn("clean_exports_file /etc/exports", script)
        self.assertIn("for f in /etc/exports.d/*", script)
        self.assertIn("/etc/exports.d/neat-sdk.exports", script)
        self.assertIn("10.0.0.244(rw,sync,no_subtree_check,no_root_squash,insecure)", script)

    def test_macos_nfs_export_allows_failed_restart_when_nfsd_is_running(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.install.subprocess.run") as run:
                _configure_nfs_export(Path(tmpdir), "192.168.1.20", "darwin", "192.168.1.10")

        run.assert_called_once()
        cmd = run.call_args[0][0]
        script = cmd[-1]
        self.assertIn("nfsd checkexports", script)
        self.assertIn("if ! nfsd restart; then", script)
        self.assertIn("nfsd status | grep -q 'nfsd is running'", script)
        self.assertIn("192.168.1.20", script)

    def test_parse_route_iface_and_source(self):
        iface, src = _parse_route_iface_and_source(
            "10.42.0.175 dev enx6c1ff720d573 src 10.42.0.1 uid 1000"
        )

        self.assertEqual(iface, "enx6c1ff720d573")
        self.assertEqual(src, "10.42.0.1")

    def test_configure_nm_shared_forwarding_inserts_sdk_bridge_allow_rule(self):
        docker_inspect = """[
          {
            "Id": "ca007b7ec8f512345678",
            "Options": {},
            "IPAM": {"Config": [{"Subnet": "172.23.0.0/16"}]}
          }
        ]"""
        nft_chain = """
table ip nm-shared-enx6c1ff720d573 {
  chain filter_forward {
    type filter hook forward priority filter; policy accept;
    ct state { established, related } accept
    oifname "enx6c1ff720d573" reject
  }
}
"""
        nft_nat_chain = """
table ip nm-shared-enx6c1ff720d573 {
  chain nat_postrouting {
    type nat hook postrouting priority srcnat; policy accept;
  }
}
"""

        def run_side_effect(cmd, **_kwargs):
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"]:
                return Mock(returncode=0, stdout="10.42.0.175 dev enx6c1ff720d573 src 10.42.0.1\n", stderr="")
            if cmd[:5] == ["/usr/bin/ip", "-o", "-4", "addr", "show"]:
                return Mock(returncode=0, stdout="2: enx6c1ff720d573 inet 10.42.0.1/24 brd 10.42.0.255 scope global enx6c1ff720d573\n", stderr="")
            if cmd[:4] == ["/usr/bin/docker", "network", "inspect", "simasdkbridge"]:
                return Mock(returncode=0, stdout=docker_inspect, stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout=nft_chain, stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "nat_postrouting"]:
                return Mock(returncode=0, stdout=nft_nat_chain, stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "insert", "rule", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout="", stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "insert", "rule", "ip", "nm-shared-enx6c1ff720d573", "nat_postrouting"]:
                return Mock(returncode=0, stdout="", stderr="")
            if cmd[:4] == ["sudo", "/usr/sbin/iptables", "-t", "nat"]:
                return Mock(returncode=0, stdout="", stderr="")
            return Mock(returncode=1, stdout="", stderr="unexpected command")

        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch(
                 "sima_cli.sdk.linux_shared_network._find_executable",
                 side_effect=lambda name: {
                     "ip": "/usr/bin/ip",
                     "docker": "/usr/bin/docker",
                     "nft": "/usr/sbin/nft",
                     "iptables": "/usr/sbin/iptables",
                 }.get(name),
             ), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run", side_effect=run_side_effect) as run:
            applied = _configure_nm_shared_devkit_forwarding("10.42.0.175")

        self.assertTrue(applied)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(
            [
                "sudo",
                "/usr/sbin/nft",
                "insert",
                "rule",
                "ip",
                "nm-shared-enx6c1ff720d573",
                "filter_forward",
                "iifname",
                "br-ca007b7ec8f5",
                "oifname",
                "enx6c1ff720d573",
                "ip",
                "saddr",
                "172.23.0.0/16",
                "ip",
                "daddr",
                "10.42.0.0/24",
                "accept",
            ],
            commands,
        )
        self.assertIn(
            [
                "sudo",
                "/usr/sbin/nft",
                "insert",
                "rule",
                "ip",
                "nm-shared-enx6c1ff720d573",
                "nat_postrouting",
                "ip",
                "saddr",
                "172.23.0.0/16",
                "oifname",
                "enx6c1ff720d573",
                "masquerade",
            ],
            commands,
        )
        self.assertIn(
            [
                "sudo",
                "/usr/sbin/nft",
                "insert",
                "rule",
                "ip",
                "nm-shared-enx6c1ff720d573",
                "filter_forward",
                "iifname",
                "enx6c1ff720d573",
                "oifname",
                "br-ca007b7ec8f5",
                "ip",
                "daddr",
                "172.23.0.0/16",
                "ct",
                "state",
                "related,established",
                "accept",
            ],
            commands,
        )

    def test_configure_nm_shared_forwarding_is_idempotent(self):
        docker_inspect = """[
          {
            "Id": "ca007b7ec8f512345678",
            "Options": {},
            "IPAM": {"Config": [{"Subnet": "172.23.0.0/16"}]}
          }
        ]"""
        nft_chain = """
table ip nm-shared-enx6c1ff720d573 {
  chain filter_forward {
    iifname "br-ca007b7ec8f5" oifname "enx6c1ff720d573" ip saddr 172.23.0.0/16 ip daddr 10.42.0.0/24 accept
    iifname "enx6c1ff720d573" oifname "br-ca007b7ec8f5" ip daddr 172.23.0.0/16 ct state established,related accept
    oifname "enx6c1ff720d573" reject
  }
}
"""

        def run_side_effect(cmd, **_kwargs):
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"]:
                return Mock(returncode=0, stdout="10.42.0.175 dev enx6c1ff720d573 src 10.42.0.1\n", stderr="")
            if cmd[:5] == ["/usr/bin/ip", "-o", "-4", "addr", "show"]:
                return Mock(returncode=0, stdout="2: enx6c1ff720d573 inet 10.42.0.1/24 brd 10.42.0.255 scope global enx6c1ff720d573\n", stderr="")
            if cmd[:4] == ["/usr/bin/docker", "network", "inspect", "simasdkbridge"]:
                return Mock(returncode=0, stdout=docker_inspect, stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout=nft_chain, stderr="")
            if cmd[:4] == ["sudo", "/usr/sbin/iptables", "-t", "nat"]:
                return Mock(returncode=0, stdout="-A POSTROUTING -s 172.23.0.0/16 ! -o br-ca007b7ec8f5 -j MASQUERADE\n", stderr="")
            return Mock(returncode=1, stdout="", stderr="unexpected command")

        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch(
                 "sima_cli.sdk.linux_shared_network._find_executable",
                 side_effect=lambda name: {
                     "ip": "/usr/bin/ip",
                     "docker": "/usr/bin/docker",
                     "nft": "/usr/sbin/nft",
                     "iptables": "/usr/sbin/iptables",
                 }.get(name),
             ), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run", side_effect=run_side_effect) as run:
            applied = _configure_nm_shared_devkit_forwarding("10.42.0.175")

        self.assertTrue(applied)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertFalse(any(cmd[:3] == ["sudo", "/usr/sbin/nft", "insert"] for cmd in commands))

    def test_configure_nm_shared_forwarding_uses_iptables_nat_fallback(self):
        docker_inspect = """[
          {
            "Id": "ca007b7ec8f512345678",
            "Options": {},
            "IPAM": {"Config": [{"Subnet": "172.23.0.0/16"}]}
          }
        ]"""
        nft_chain = """
table ip nm-shared-enx6c1ff720d573 {
  chain filter_forward {
    oifname "enx6c1ff720d573" reject
  }
}
"""

        def run_side_effect(cmd, **_kwargs):
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"]:
                return Mock(returncode=0, stdout="10.42.0.175 dev enx6c1ff720d573 src 10.42.0.1\n", stderr="")
            if cmd[:5] == ["/usr/bin/ip", "-o", "-4", "addr", "show"]:
                return Mock(returncode=0, stdout="2: enx6c1ff720d573 inet 10.42.0.1/24 brd 10.42.0.255 scope global enx6c1ff720d573\n", stderr="")
            if cmd[:4] == ["/usr/bin/docker", "network", "inspect", "simasdkbridge"]:
                return Mock(returncode=0, stdout=docker_inspect, stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout=nft_chain, stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "nat_postrouting"]:
                return Mock(returncode=1, stdout="", stderr="no such chain")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "insert", "rule", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout="", stderr="")
            if cmd == ["sudo", "/usr/sbin/iptables", "-t", "nat", "-S", "POSTROUTING"]:
                return Mock(returncode=0, stdout="", stderr="")
            if cmd[:6] == ["sudo", "/usr/sbin/iptables", "-t", "nat", "-C", "POSTROUTING"]:
                return Mock(returncode=1, stdout="", stderr="missing")
            if cmd[:6] == ["sudo", "/usr/sbin/iptables", "-t", "nat", "-I", "POSTROUTING"]:
                return Mock(returncode=0, stdout="", stderr="")
            return Mock(returncode=1, stdout="", stderr="unexpected command")

        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch(
                 "sima_cli.sdk.linux_shared_network._find_executable",
                 side_effect=lambda name: {
                     "ip": "/usr/bin/ip",
                     "docker": "/usr/bin/docker",
                     "nft": "/usr/sbin/nft",
                     "iptables": "/usr/sbin/iptables",
                 }.get(name),
             ), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run", side_effect=run_side_effect) as run:
            applied = _configure_nm_shared_devkit_forwarding("10.42.0.175")

        self.assertTrue(applied)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(
            [
                "sudo",
                "/usr/sbin/iptables",
                "-t",
                "nat",
                "-I",
                "POSTROUTING",
                "1",
                "-s",
                "172.23.0.0/16",
                "-o",
                "enx6c1ff720d573",
                "-j",
                "MASQUERADE",
            ],
            commands,
        )

    def test_configure_nm_shared_forwarding_skips_wsl(self):
        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch("sima_cli.sdk.linux_shared_network._is_wsl", return_value=True), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run") as run:
            applied = _configure_nm_shared_devkit_forwarding("10.42.0.175")

        self.assertFalse(applied)
        run.assert_not_called()

    def test_configure_nm_shared_devkit_internet_adds_forwarding_and_nat(self):
        nft_chain = """
table ip nm-shared-enx6c1ff720d573 {
  chain filter_forward {
    oifname "enx6c1ff720d573" reject
  }
}
"""

        def run_side_effect(cmd, **_kwargs):
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"] and cmd[-1] == "10.42.0.175":
                return Mock(returncode=0, stdout="10.42.0.175 dev enx6c1ff720d573 src 10.42.0.1\n", stderr="")
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"] and cmd[-1] == "8.8.8.8":
                return Mock(returncode=0, stdout="8.8.8.8 via 192.168.86.1 dev enp6s0 src 192.168.86.42\n", stderr="")
            if cmd[:5] == ["/usr/bin/ip", "-o", "-4", "addr", "show"]:
                return Mock(returncode=0, stdout="2: enx6c1ff720d573 inet 10.42.0.1/24 brd 10.42.0.255 scope global enx6c1ff720d573\n", stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout=nft_chain, stderr="")
            if cmd[:4] == ["sudo", "/usr/sbin/sysctl", "-w", "net.ipv4.ip_forward=1"]:
                return Mock(returncode=0, stdout="net.ipv4.ip_forward = 1\n", stderr="")
            if cmd[:3] == ["sudo", "/usr/sbin/iptables", "-C"]:
                return Mock(returncode=1, stdout="", stderr="missing")
            if cmd[:4] == ["sudo", "/usr/sbin/iptables", "-t", "nat"] and "-C" in cmd:
                return Mock(returncode=1, stdout="", stderr="missing")
            if cmd[:3] == ["sudo", "/usr/sbin/iptables", "-I"]:
                return Mock(returncode=0, stdout="", stderr="")
            if cmd[:4] == ["sudo", "/usr/sbin/iptables", "-t", "nat"] and "-I" in cmd:
                return Mock(returncode=0, stdout="", stderr="")
            return Mock(returncode=1, stdout="", stderr="unexpected command")

        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch(
                 "sima_cli.sdk.linux_shared_network._find_executable",
                 side_effect=lambda name: {
                     "ip": "/usr/bin/ip",
                     "nft": "/usr/sbin/nft",
                     "iptables": "/usr/sbin/iptables",
                     "sysctl": "/usr/sbin/sysctl",
                 }.get(name),
             ), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run", side_effect=run_side_effect) as run:
            applied = _configure_nm_shared_devkit_internet("10.42.0.175")

        self.assertTrue(applied)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(
            [
                "sudo",
                "/usr/sbin/iptables",
                "-I",
                "FORWARD",
                "1",
                "-i",
                "enx6c1ff720d573",
                "-o",
                "enp6s0",
                "-s",
                "10.42.0.0/24",
                "-j",
                "ACCEPT",
            ],
            commands,
        )
        self.assertIn(
            [
                "sudo",
                "/usr/sbin/iptables",
                "-I",
                "FORWARD",
                "2",
                "-i",
                "enp6s0",
                "-o",
                "enx6c1ff720d573",
                "-d",
                "10.42.0.0/24",
                "-m",
                "conntrack",
                "--ctstate",
                "RELATED,ESTABLISHED",
                "-j",
                "ACCEPT",
            ],
            commands,
        )
        self.assertIn(
            [
                "sudo",
                "/usr/sbin/iptables",
                "-t",
                "nat",
                "-I",
                "POSTROUTING",
                "1",
                "-s",
                "10.42.0.0/24",
                "-o",
                "enp6s0",
                "-j",
                "MASQUERADE",
            ],
            commands,
        )

    def test_configure_nm_shared_devkit_internet_is_idempotent(self):
        nft_chain = """
table ip nm-shared-enx6c1ff720d573 {
  chain filter_forward {
    oifname "enx6c1ff720d573" reject
  }
}
"""

        def run_side_effect(cmd, **_kwargs):
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"] and cmd[-1] == "10.42.0.175":
                return Mock(returncode=0, stdout="10.42.0.175 dev enx6c1ff720d573 src 10.42.0.1\n", stderr="")
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"] and cmd[-1] == "8.8.8.8":
                return Mock(returncode=0, stdout="8.8.8.8 via 192.168.86.1 dev enp6s0 src 192.168.86.42\n", stderr="")
            if cmd[:5] == ["/usr/bin/ip", "-o", "-4", "addr", "show"]:
                return Mock(returncode=0, stdout="2: enx6c1ff720d573 inet 10.42.0.1/24 brd 10.42.0.255 scope global enx6c1ff720d573\n", stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout=nft_chain, stderr="")
            if cmd[:4] == ["sudo", "/usr/sbin/sysctl", "-w", "net.ipv4.ip_forward=1"]:
                return Mock(returncode=0, stdout="net.ipv4.ip_forward = 1\n", stderr="")
            if cmd[:3] == ["sudo", "/usr/sbin/iptables", "-C"]:
                return Mock(returncode=0, stdout="", stderr="")
            if cmd[:4] == ["sudo", "/usr/sbin/iptables", "-t", "nat"] and "-C" in cmd:
                return Mock(returncode=0, stdout="", stderr="")
            return Mock(returncode=1, stdout="", stderr="unexpected command")

        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch(
                 "sima_cli.sdk.linux_shared_network._find_executable",
                 side_effect=lambda name: {
                     "ip": "/usr/bin/ip",
                     "nft": "/usr/sbin/nft",
                     "iptables": "/usr/sbin/iptables",
                     "sysctl": "/usr/sbin/sysctl",
                 }.get(name),
             ), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run", side_effect=run_side_effect) as run:
            applied = _configure_nm_shared_devkit_internet("10.42.0.175")

        self.assertTrue(applied)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertFalse(any(cmd[:3] == ["sudo", "/usr/sbin/iptables", "-I"] for cmd in commands))
        self.assertFalse(any(cmd[:5] == ["sudo", "/usr/sbin/iptables", "-t", "nat", "-I"] for cmd in commands))

    def test_configure_nm_shared_devkit_internet_skips_wsl(self):
        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch("sima_cli.sdk.linux_shared_network._is_wsl", return_value=True), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run") as run:
            applied = _configure_nm_shared_devkit_internet("10.42.0.175")

        self.assertFalse(applied)
        run.assert_not_called()

    def test_configure_nm_shared_devkit_ipv6_internet_adds_forwarding_and_nat(self):
        nft_chain = """
table ip nm-shared-enx6c1ff720d573 {
  chain filter_forward {
    oifname "enx6c1ff720d573" reject
  }
}
"""
        nft6_chain = """
table ip6 nm-shared-enx6c1ff720d573 {
  chain filter_forward {
    oifname "enx6c1ff720d573" reject
  }
}
"""

        def run_side_effect(cmd, **_kwargs):
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"]:
                return Mock(returncode=0, stdout="10.42.0.175 dev enx6c1ff720d573 src 10.42.0.1\n", stderr="")
            if cmd[:6] == ["/usr/bin/ip", "-o", "-6", "route", "show", "default"]:
                return Mock(returncode=0, stdout="default via fe80::1 dev enp6s0 proto ra metric 100 pref medium\n", stderr="")
            if cmd[:7] == ["/usr/bin/ip", "-o", "-6", "addr", "show", "dev", "enx6c1ff720d573"]:
                return Mock(returncode=0, stdout="2: enx6c1ff720d573 inet6 fd42:42::1/64 scope global\n", stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout=nft_chain, stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip6", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout=nft6_chain, stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "insert", "rule", "ip6", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout="", stderr="")
            if cmd[:4] == ["sudo", "/usr/sbin/sysctl", "-w", "net.ipv6.conf.all.forwarding=1"]:
                return Mock(returncode=0, stdout="net.ipv6.conf.all.forwarding = 1\n", stderr="")
            if cmd[:3] == ["sudo", "/usr/sbin/ip6tables", "-C"]:
                return Mock(returncode=1, stdout="", stderr="missing")
            if cmd[:4] == ["sudo", "/usr/sbin/ip6tables", "-t", "nat"] and "-C" in cmd:
                return Mock(returncode=1, stdout="", stderr="missing")
            if cmd[:3] == ["sudo", "/usr/sbin/ip6tables", "-I"]:
                return Mock(returncode=0, stdout="", stderr="")
            if cmd[:4] == ["sudo", "/usr/sbin/ip6tables", "-t", "nat"] and "-I" in cmd:
                return Mock(returncode=0, stdout="", stderr="")
            return Mock(returncode=1, stdout="", stderr="unexpected command")

        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch(
                 "sima_cli.sdk.linux_shared_network._find_executable",
                 side_effect=lambda name: {
                     "ip": "/usr/bin/ip",
                     "nft": "/usr/sbin/nft",
                     "ip6tables": "/usr/sbin/ip6tables",
                     "sysctl": "/usr/sbin/sysctl",
                 }.get(name),
             ), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run", side_effect=run_side_effect) as run:
            applied = _configure_nm_shared_devkit_ipv6_internet("10.42.0.175")

        self.assertTrue(applied)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(
            [
                "sudo",
                "/usr/sbin/ip6tables",
                "-t",
                "nat",
                "-I",
                "POSTROUTING",
                "1",
                "-s",
                "fd42:42::/64",
                "-o",
                "enp6s0",
                "-j",
                "MASQUERADE",
            ],
            commands,
        )
        self.assertTrue(any(cmd[:7] == ["sudo", "/usr/sbin/nft", "insert", "rule", "ip6", "nm-shared-enx6c1ff720d573", "filter_forward"] for cmd in commands))

    def test_configure_nm_shared_devkit_ipv6_internet_skips_without_host_ipv6(self):
        def run_side_effect(cmd, **_kwargs):
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"]:
                return Mock(returncode=0, stdout="10.42.0.175 dev enx6c1ff720d573 src 10.42.0.1\n", stderr="")
            if cmd[:6] == ["/usr/bin/ip", "-o", "-6", "route", "show", "default"]:
                return Mock(returncode=1, stdout="", stderr="network unreachable")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout='oifname "enx6c1ff720d573" reject\n', stderr="")
            return Mock(returncode=1, stdout="", stderr="unexpected command")

        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch(
                 "sima_cli.sdk.linux_shared_network._find_executable",
                 side_effect=lambda name: {
                     "ip": "/usr/bin/ip",
                     "nft": "/usr/sbin/nft",
                     "ip6tables": "/usr/sbin/ip6tables",
                 }.get(name),
             ), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run", side_effect=run_side_effect) as run:
            applied = _configure_nm_shared_devkit_ipv6_internet("10.42.0.175")

        self.assertFalse(applied)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertFalse(any(cmd[:2] == ["sudo", "/usr/sbin/ip6tables"] for cmd in commands))

    def test_disable_nm_shared_devkit_ipv6_modifies_host_connection(self):
        def run_side_effect(cmd, **_kwargs):
            if cmd[:4] == ["/usr/bin/ip", "-o", "-4", "route"]:
                return Mock(returncode=0, stdout="10.42.0.175 dev enx6c1ff720d573 src 10.42.0.1\n", stderr="")
            if cmd[:7] == ["sudo", "/usr/sbin/nft", "list", "chain", "ip", "nm-shared-enx6c1ff720d573", "filter_forward"]:
                return Mock(returncode=0, stdout='oifname "enx6c1ff720d573" reject\n', stderr="")
            if cmd[:5] == ["/usr/bin/nmcli", "-g", "GENERAL.CONNECTION", "device", "show"]:
                return Mock(returncode=0, stdout="Wired shared connection\n", stderr="")
            if cmd[:5] == ["sudo", "/usr/bin/nmcli", "connection", "modify", "Wired shared connection"]:
                return Mock(returncode=0, stdout="", stderr="")
            if cmd[:5] == ["sudo", "/usr/bin/nmcli", "device", "reapply", "enx6c1ff720d573"]:
                return Mock(returncode=0, stdout="", stderr="")
            return Mock(returncode=1, stdout="", stderr="unexpected command")

        with patch("sima_cli.sdk.linux_shared_network.platform.system", return_value="Linux"), \
             patch(
                 "sima_cli.sdk.linux_shared_network._find_executable",
                 side_effect=lambda name: {
                     "ip": "/usr/bin/ip",
                     "nft": "/usr/sbin/nft",
                     "nmcli": "/usr/bin/nmcli",
                 }.get(name),
             ), \
             patch("sima_cli.sdk.linux_shared_network.subprocess.run", side_effect=run_side_effect) as run:
            applied = _disable_nm_shared_devkit_ipv6("10.42.0.175")

        self.assertTrue(applied)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(
            [
                "sudo",
                "/usr/bin/nmcli",
                "connection",
                "modify",
                "Wired shared connection",
                "ipv6.method",
                "ignore",
            ],
            commands,
        )

    def test_launch_sdk_tool_uses_attach_shell_path_when_no_command(self):
        with patch("sima_cli.sdk.commands.exec_container_cmd") as exec_container_cmd:
            launch_sdk_tool("neat", (), ctx=None)

        exec_container_cmd.assert_called_once_with(None, "neat", None)

    def test_launch_sdk_tool_preserves_explicit_command(self):
        with patch("sima_cli.sdk.commands.exec_container_cmd") as exec_container_cmd:
            launch_sdk_tool("neat", ("echo", "hello"), ctx=None)

        exec_container_cmd.assert_called_once_with(None, "neat", "echo hello")

    def test_launch_sdk_tool_warns_for_legacy_palette_sdks(self):
        with patch("sima_cli.sdk.commands.console.print") as console_print, \
             patch("sima_cli.sdk.commands.should_show_post_neat_ga_deprecation_notice", return_value=True), \
             patch("sima_cli.sdk.commands.exec_container_cmd"):
            for tool in ("elxr", "model", "yocto", "mpk"):
                with self.subTest(tool=tool):
                    console_print.reset_mock()

                    launch_sdk_tool(tool, (), ctx=None)

                    console_print.assert_called_once()
                    panel = console_print.call_args.args[0]
                    self.assertEqual(panel.title, "Legacy Palette SDK")
                    self.assertEqual(panel.border_style, "yellow")
                    self.assertIn("Palette Neat", panel.renderable)
                    self.assertIn("https://community.sima.ai", panel.renderable)

    def test_launch_sdk_tool_suppresses_legacy_palette_warning_before_neat_ga(self):
        with patch("sima_cli.sdk.commands.console.print") as console_print, \
             patch("sima_cli.sdk.commands.should_show_post_neat_ga_deprecation_notice", return_value=False), \
             patch("sima_cli.sdk.commands.exec_container_cmd") as exec_container_cmd:
            launch_sdk_tool("mpk", (), ctx=None)

        console_print.assert_not_called()
        exec_container_cmd.assert_called_once_with(None, "mpk", None)

    def test_launch_sdk_tool_does_not_warn_for_neat_sdk(self):
        with patch("sima_cli.sdk.commands.console.print") as console_print, \
             patch("sima_cli.sdk.commands.should_show_post_neat_ga_deprecation_notice", return_value=True), \
             patch("sima_cli.sdk.commands.exec_container_cmd"):
            launch_sdk_tool("neat", (), ctx=None)

        console_print.assert_not_called()

    def test_neat_uses_running_container_without_recovery(self):
        with patch("sima_cli.sdk.commands.exec_container_cmd") as exec_cmd, \
             patch("sima_cli.sdk.commands._start_stopped_neat_container") as start_stopped:
            launch_sdk_tool("neat", (), ctx=None, recover_unavailable=True)

        exec_cmd.assert_called_once_with(None, "neat", None, raise_on_missing=True)
        start_stopped.assert_not_called()

    def test_neat_starts_stopped_container_when_unavailable(self):
        stopped_container = {
            "Names": "ghcr.io-sima-neat-sdk-v2.1.2",
            "Image": "ghcr.io/sima/neat-sdk:v2.1.2",
            "State": "exited",
            "Status": "Exited (0) 1 minute ago",
        }
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch(
                 "sima_cli.sdk.commands.exec_container_cmd",
                 side_effect=[SdkContainerUnavailable("missing"), None],
             ) as exec_cmd, \
             patch("sima_cli.sdk.commands.get_all_containers", return_value=[stopped_container]), \
             patch("sima_cli.sdk.commands.ensure_existing_neat_container_startable") as ensure_startable, \
             patch("sima_cli.sdk.commands.subprocess.run") as run:
            result = CliRunner().invoke(sdk, ["neat"])

        self.assertEqual(result.exit_code, 0, result.output)
        ensure_startable.assert_called_once_with("ghcr.io-sima-neat-sdk-v2.1.2")
        self.assertIn("Starting existing Neat SDK container", result.output)
        run.assert_called_once_with(
            ["docker", "start", "ghcr.io-sima-neat-sdk-v2.1.2"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(exec_cmd.call_count, 2)
        exec_cmd.assert_any_call(ANY, "neat", None, raise_on_missing=True)
        exec_cmd.assert_any_call(ANY, "neat", None)

    def test_neat_starts_and_enters_only_selected_stopped_container(self):
        containers = [
            {
                "Names": "ghcr.io-sima-neat-sdk-v2.1.2",
                "Image": "ghcr.io/sima/neat-sdk:v2.1.2",
                "State": "exited",
                "Status": "Exited (0) 1 minute ago",
            },
            {
                "Names": "ghcr.io-sima-neat-sdk-v2.1.3",
                "Image": "ghcr.io/sima/neat-sdk:v2.1.3",
                "State": "exited",
                "Status": "Exited (0) 1 minute ago",
            },
        ]
        selected_name = "ghcr.io-sima-neat-sdk-v2.1.3"
        selected_running = {**containers[1], "State": "running", "Status": "Up 1 second"}
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch(
                 "sima_cli.sdk.cmdexec.get_all_containers",
                 side_effect=[[], [selected_running]],
             ), \
             patch("sima_cli.sdk.commands.get_all_containers", return_value=containers), \
             patch("sima_cli.sdk.commands.select_containers", return_value=selected_name) as select, \
             patch("sima_cli.sdk.commands.ensure_existing_neat_container_startable") as ensure_startable, \
             patch("sima_cli.sdk.cmdexec.check_os", return_value="linux"), \
             patch("sima_cli.sdk.cmdexec.detect_current_user", return_value=("developer", 1000, 1000)), \
             patch("sima_cli.sdk.commands.subprocess.run", return_value=Mock(returncode=0)) as run:
            result = CliRunner().invoke(sdk, ["neat"])

        self.assertEqual(result.exit_code, 0, result.output)
        select.assert_called_once_with(containers, single_select=True)
        ensure_startable.assert_called_once_with(selected_name)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0], ["docker", "start", selected_name])
        self.assertEqual(
            run.call_args_list[1].args[0],
            ["docker", "exec", "-it", "-u", "developer", selected_name, "bash", "-l"],
        )

    def test_neat_cancelled_selection_starts_nothing(self):
        containers = [
            {
                "Names": "ghcr.io-sima-neat-sdk-v2.1.2",
                "Image": "ghcr.io/sima/neat-sdk:v2.1.2",
                "State": "exited",
            },
            {
                "Names": "ghcr.io-sima-neat-sdk-v2.1.3",
                "Image": "ghcr.io/sima/neat-sdk:v2.1.3",
                "State": "exited",
            },
        ]
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch(
                 "sima_cli.sdk.commands.exec_container_cmd",
                 side_effect=SdkContainerUnavailable("missing"),
             ) as exec_cmd, \
             patch("sima_cli.sdk.commands.get_all_containers", return_value=containers), \
             patch("sima_cli.sdk.commands.select_containers", return_value=None), \
             patch("sima_cli.sdk.commands.ensure_existing_neat_container_startable") as ensure_startable, \
             patch("sima_cli.sdk.commands.subprocess.run") as run:
            result = CliRunner().invoke(sdk, ["neat"])

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("No Neat SDK container selected", result.output)
        self.assertIn("sima-cli sdk -v VERSION neat", result.output)
        exec_cmd.assert_called_once_with(ANY, "neat", None, raise_on_missing=True)
        ensure_startable.assert_not_called()
        run.assert_not_called()

    def test_neat_starts_only_version_matching_stopped_containers(self):
        containers = [
            {
                "Names": "ghcr.io-sima-neat-sdk-v2.1.2",
                "Image": "ghcr.io/sima/neat-sdk:v2.1.2",
                "State": "exited",
                "Status": "Exited (0) 1 minute ago",
            },
            {
                "Names": "ghcr.io-sima-neat-sdk-v2.1.3",
                "Image": "ghcr.io/sima/neat-sdk:v2.1.3",
                "State": "exited",
                "Status": "Exited (0) 1 minute ago",
            },
        ]
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch(
                 "sima_cli.sdk.commands.exec_container_cmd",
                 side_effect=[SdkContainerUnavailable("missing"), None],
             ), \
             patch("sima_cli.sdk.commands.get_all_containers", return_value=containers), \
             patch("sima_cli.sdk.commands.select_containers") as select, \
             patch("sima_cli.sdk.commands.ensure_existing_neat_container_startable"), \
             patch("sima_cli.sdk.commands.subprocess.run") as run:
            result = CliRunner().invoke(sdk, ["-v", "v2.1.2", "neat"])

        self.assertEqual(result.exit_code, 0, result.output)
        run.assert_called_once_with(
            ["docker", "start", "ghcr.io-sima-neat-sdk-v2.1.2"],
            check=True,
            capture_output=True,
            text=True,
        )
        select.assert_not_called()

    def test_neat_reports_setup_when_no_stopped_container_exists(self):
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch(
                 "sima_cli.sdk.commands.exec_container_cmd",
                 side_effect=SdkContainerUnavailable("missing"),
             ), \
             patch("sima_cli.sdk.commands.get_all_containers", return_value=[]), \
             patch("sima_cli.sdk.commands.subprocess.run") as run:
            result = CliRunner().invoke(sdk, ["neat"])

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("No stopped Neat SDK containers found", result.output)
        self.assertIn("sima-cli sdk setup", result.output)
        run.assert_not_called()

    def test_neat_preserves_passthrough_yes_flag(self):
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.launch_sdk_tool") as launch:
            result = CliRunner().invoke(sdk, ["neat", "python", "script.py", "-y"])

        self.assertEqual(result.exit_code, 0, result.output)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0], "neat")
        self.assertEqual(launch.call_args.args[1], ("python", "script.py", "-y"))
        self.assertTrue(launch.call_args.kwargs["recover_unavailable"])

    def test_setup_help_includes_model_compiler_flag_and_legacy_alias(self):
        with patch("sima_cli.sdk.commands.check_and_start_docker"):
            result = CliRunner().invoke(sdk, ["setup", "--help"])

        self.assertEqual(result.exit_code, 0)
        self.assertIn("--no-model-compiler", result.output)
        self.assertIn("--no-model-sdk", result.output)

    def test_setup_accepts_no_model_compiler_aliases(self):
        for flag in ("--no-model-compiler", "--no-model-sdk"):
            with self.subTest(flag=flag), \
                 patch("sima_cli.sdk.commands.check_and_start_docker"), \
                 patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
                result = CliRunner().invoke(sdk, ["setup", flag, "-y", "-n"])

                self.assertEqual(result.exit_code, 0)
                self.assertTrue(setup_start.call_args.kwargs["no_model_sdk"])

    def test_setup_help_hides_edgematic_studio_flags_and_aliases(self):
        with patch("sima_cli.sdk.commands.check_and_start_docker"):
            result = CliRunner().invoke(sdk, ["setup", "--help"])

        self.assertEqual(result.exit_code, 0)
        self.assertNotIn("--edgematic-studio", result.output)
        self.assertNotIn("--studio", result.output)
        self.assertNotIn("--edgematic-studio-port", result.output)
        self.assertNotIn("--studio-port", result.output)
        self.assertNotIn("--no-edgematic-studio", result.output)
        self.assertNotIn("--no-studio", result.output)

        self.assertNotIn("Edgematic Studio", result.output)

    def test_setup_accepts_edgematic_studio_aliases(self):
        for flag in ("--edgematic-studio", "--studio"):
            with self.subTest(flag=flag), \
                 patch("sima_cli.sdk.commands.check_and_start_docker"), \
                 patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
                result = CliRunner().invoke(sdk, ["setup", flag, "-y", "-n"])

                self.assertEqual(result.exit_code, 0)
                self.assertTrue(setup_start.call_args.kwargs["edgematic_studio"])
                self.assertFalse(setup_start.call_args.kwargs["edgematic_studio_port"])

    def test_setup_accepts_edgematic_studio_port_aliases(self):
        for flag in ("--edgematic-studio-port", "--studio-port"):
            with self.subTest(flag=flag), \
                 patch("sima_cli.sdk.commands.check_and_start_docker"), \
                 patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
                result = CliRunner().invoke(sdk, ["setup", flag, "-y", "-n"])

                self.assertEqual(result.exit_code, 0)
                self.assertTrue(setup_start.call_args.kwargs["edgematic_studio_port"])
                self.assertFalse(setup_start.call_args.kwargs["edgematic_studio"])

    def test_setup_passes_no_edgematic_studio_options_by_default(self):
        # The default (install and publish) is resolved in setup_and_start.
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = CliRunner().invoke(sdk, ["setup", "-y", "-n"])

        self.assertEqual(result.exit_code, 0)
        self.assertFalse(setup_start.call_args.kwargs["edgematic_studio"])
        self.assertFalse(setup_start.call_args.kwargs["no_edgematic_studio"])
        self.assertFalse(setup_start.call_args.kwargs["edgematic_studio_port"])

    def test_setup_accepts_no_edgematic_studio_aliases(self):
        for flag in ("--no-edgematic-studio", "--no-studio"):
            with self.subTest(flag=flag), \
                 patch("sima_cli.sdk.commands.check_and_start_docker"), \
                 patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
                result = CliRunner().invoke(sdk, ["setup", flag, "-y", "-n"])

                self.assertEqual(result.exit_code, 0)
                self.assertTrue(setup_start.call_args.kwargs["no_edgematic_studio"])
                self.assertFalse(setup_start.call_args.kwargs["edgematic_studio"])

    def test_setup_rejects_edgematic_studio_options_with_their_negative_form(self):
        for option in ("--edgematic-studio", "--edgematic-studio-port"):
            with self.subTest(option=option), \
                 patch("sima_cli.sdk.commands.check_and_start_docker"), \
                 patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
                result = CliRunner().invoke(
                    sdk, ["setup", option, "--no-edgematic-studio", "-y", "-n"]
                )

                self.assertEqual(result.exit_code, 2)
                self.assertIn(f"{option} cannot be used with --no-edgematic-studio", result.output)
                setup_start.assert_not_called()

    def test_neat_port_allocator_uses_defaults_when_available(self):
        with patch("sima_cli.sdk.neat._is_port_available", return_value=True):
            port_map, port_args = allocate_neat_ports()

        self.assertEqual(port_map["mainUI"]["host"], 9900)
        self.assertEqual(port_map["codeUI"]["host"], 9999)
        self.assertEqual(port_map["codeUIHttps"]["host"], 10000)
        self.assertEqual(port_map["videoUI"]["host"], 8081)
        self.assertEqual(port_map["webrtcWhip"]["host"], 8889)
        self.assertEqual(port_map["webrtcWhipIce"]["host"], 8189)
        self.assertEqual(
            port_map["webrtcWhipIce"]["container"],
            port_map["webrtcWhipIce"]["host"],
            "the ICE port is written into SDP, so it cannot be remapped",
        )
        self.assertEqual(port_map["webSSH"]["host"], 8022)
        self.assertEqual(port_map["rtsp"]["tcp"]["host"], 8554)
        self.assertNotIn("udp", port_map["rtsp"])
        self.assertEqual(port_map["videoUDP"]["hostStart"], 9000)
        self.assertEqual(port_map["insightVideoChannels"], 4)
        self.assertEqual(port_map["videoUDP"]["hostEnd"], 9003)
        self.assertEqual(port_map["metadataUDP"]["hostStart"], 9100)
        self.assertEqual(port_map["metadataUDP"]["hostEnd"], 9103)
        self.assertEqual(port_map["webRTC"]["hostStart"], 40000)
        self.assertEqual(port_map["webRTC"]["hostEnd"], 40007)
        self.assertIn("8022:8022/tcp", port_args)
        self.assertIn("8889:8889/tcp", port_args)
        self.assertIn("8189:8189/udp", port_args)
        self.assertIn("9999:9999/tcp", port_args)
        self.assertIn("10000:10000/tcp", port_args)
        self.assertIn("9000-9003:9000-9003/udp", port_args)
        self.assertIn("9100-9103:9100-9103/udp", port_args)
        self.assertIn("40000-40007:40000-40007/udp", port_args)

    def test_neat_port_allocator_scales_ranges_to_requested_channels(self):
        with patch("sima_cli.sdk.neat._is_port_available", return_value=True):
            port_map, port_args = allocate_neat_ports(insight_video_channels=80)

        self.assertEqual(port_map["insightVideoChannels"], 80)
        self.assertEqual(port_map["videoUDP"]["hostEnd"], 9079)
        self.assertEqual(port_map["metadataUDP"]["hostEnd"], 9179)
        self.assertEqual(port_map["webRTC"]["hostEnd"], 40159)
        self.assertIn("40000-40159:40000-40159/udp", port_args)

    def test_neat_port_allocator_rejects_invalid_channel_count(self):
        for channels in (0, 81, True, 4.5):
            with self.subTest(channels=channels), self.assertRaises(ValueError):
                allocate_neat_ports(insight_video_channels=channels)

    def test_neat_port_allocator_no_insight_skips_insight_ports(self):
        with patch("sima_cli.sdk.neat._is_port_available", return_value=True):
            port_map, port_args = allocate_neat_ports(no_insight=True)

        self.assertNotIn("mainUI", port_map)
        self.assertNotIn("codeUI", port_map)
        self.assertNotIn("videoUI", port_map)
        self.assertNotIn("webrtcWhip", port_map)
        self.assertNotIn("webrtcWhipIce", port_map)
        self.assertNotIn("videoUDP", port_map)
        self.assertNotIn("metadataUDP", port_map)
        self.assertNotIn("webRTC", port_map)
        self.assertNotIn("rtsp", port_map)
        self.assertNotIn("webSSH", port_map)
        self.assertNotIn("cert", port_map)
        self.assertEqual(port_args, [])
        for mapping in port_args:
            self.assertNotIn("8022", mapping)
            self.assertNotIn("8554", mapping)
            self.assertNotIn("9900", mapping)
            self.assertNotIn("9999", mapping)
            self.assertNotIn("8081", mapping)
            self.assertNotIn("9000-9079", mapping)
            self.assertNotIn("9100-9179", mapping)
            self.assertNotIn("40000", mapping)

    def test_neat_port_allocator_publishes_edgematic_studio_when_asked(self):
        with patch("sima_cli.sdk.neat._is_port_available", return_value=True):
            port_map, port_args = allocate_neat_ports(publish_edgematic_studio_port=True)

        self.assertEqual(
            port_map["edgematicStudio"],
            {"protocol": "tcp", "host": 8088, "container": EDGEMATIC_STUDIO_CONTAINER_PORT},
        )
        self.assertIn("8088:8088/tcp", port_args)

    def test_neat_port_allocator_omits_edgematic_studio_by_default(self):
        # The allocator publishes only what setup resolved; the default lives in
        # resolve_edgematic_studio_choice.
        with patch("sima_cli.sdk.neat._is_port_available", return_value=True):
            port_map, port_args = allocate_neat_ports()

        self.assertNotIn("edgematicStudio", port_map)
        self.assertFalse([arg for arg in port_args if arg.endswith(":8088/tcp")])

    def test_neat_port_allocator_no_insight_skips_edgematic_studio(self):
        # Studio needs the Insight APIs, so the port is pointless without them.
        with patch("sima_cli.sdk.neat._is_port_available", return_value=True):
            port_map, port_args = allocate_neat_ports(
                no_insight=True,
                publish_edgematic_studio_port=True,
            )

        self.assertNotIn("edgematicStudio", port_map)
        self.assertEqual(port_args, [])

    def test_neat_port_allocator_moves_edgematic_studio_host_port_when_busy(self):
        def is_available(port, protocol):
            return not (protocol == "tcp" and port == 8088)

        with patch("sima_cli.sdk.neat._is_port_available", side_effect=is_available), \
             patch("sima_cli.sdk.neat.random.randint", return_value=18500):
            port_map, port_args = allocate_neat_ports(publish_edgematic_studio_port=True)

        # Safe to drift: Studio's origin guard compares Origin against the request Host.
        self.assertEqual(port_map["edgematicStudio"]["host"], 18500)
        self.assertEqual(port_map["edgematicStudio"]["container"], 8088)
        self.assertIn("18500:8088/tcp", port_args)

    def test_neat_port_allocator_moves_webrtc_whip_ice_and_keeps_it_identity_mapped_when_busy(self):
        # The port-conflict case: when the default ICE port 8189 is already taken
        # on the host, it must move to a free port — but host and container must
        # stay equal, because MediaMTX writes this port into its SDP answer and
        # Docker does not rewrite it, so a drifted mapping would advertise a port
        # nothing is listening on. Unlike edgematicStudio above, which may drift.
        def is_available(port, protocol):
            return not (protocol == "udp" and port == 8189)

        with patch("sima_cli.sdk.neat._is_port_available", side_effect=is_available), \
             patch("sima_cli.sdk.neat.random.randint", return_value=18189):
            port_map, port_args = allocate_neat_ports()

        self.assertNotEqual(port_map["webrtcWhipIce"]["host"], 8189, "moved off the busy default")
        self.assertEqual(port_map["webrtcWhipIce"]["host"], 18189)
        self.assertEqual(
            port_map["webrtcWhipIce"]["container"],
            port_map["webrtcWhipIce"]["host"],
            "identity must survive the remap or the advertised SDP port breaks",
        )
        self.assertIn("18189:18189/udp", port_args)
        # The WHIP signalling port (8889) was free, so it is unaffected.
        self.assertEqual(port_map["webrtcWhip"]["host"], 8889)

    def test_reserved_ports_include_edgematic_studio_after_collision(self):
        with patch("sima_cli.sdk.neat._is_port_available", return_value=True):
            port_map, _ = allocate_neat_ports(publish_edgematic_studio_port=True)

        self.assertIn(("tcp", 8088), reserved_ports_from_neat_port_map(port_map))

    def test_neat_port_allocator_moves_udp_range_as_contiguous_block(self):
        def is_available(port, protocol):
            if protocol == "udp" and port == 9002:
                return False
            return True

        with patch("sima_cli.sdk.neat._is_port_available", side_effect=is_available), \
             patch("sima_cli.sdk.neat.random.shuffle", side_effect=lambda values: None):
            port_map, port_args = allocate_neat_ports()

        self.assertEqual(port_map["videoUDP"]["hostStart"], 18000)
        self.assertEqual(port_map["videoUDP"]["hostEnd"], 18003)
        self.assertIn("18000-18003:9000-9003/udp", port_args)
        self.assertEqual(port_map["webRTC"]["hostStart"], 40000)
        self.assertIn("40000-40007:40000-40007/udp", port_args)

    def test_neat_port_allocator_respects_reserved_ports_from_failed_docker_run(self):
        reserved_ports = {
            ("udp", port) for port in range(9000, 9004)
        }

        with patch("sima_cli.sdk.neat._is_port_available", return_value=True), \
             patch("sima_cli.sdk.neat.random.shuffle", side_effect=lambda values: None):
            port_map, port_args = allocate_neat_ports(reserved_ports=reserved_ports)

        self.assertEqual(port_map["videoUDP"]["hostStart"], 18000)
        self.assertEqual(port_map["videoUDP"]["hostEnd"], 18003)
        self.assertIn("18000-18003:9000-9003/udp", port_args)

    def test_neat_port_allocator_moves_webrtc_range_past_busy_udp_port(self):
        def is_available(port, protocol):
            return not (protocol == "udp" and port == 40002)

        with patch("sima_cli.sdk.neat._is_port_available", side_effect=is_available):
            port_map, port_args = allocate_neat_ports()

        self.assertEqual(port_map["webRTC"]["hostStart"], 40003)
        self.assertEqual(port_map["webRTC"]["hostEnd"], 40010)
        self.assertEqual(port_map["webRTC"]["containerStart"], 40003)
        self.assertEqual(port_map["webRTC"]["containerEnd"], 40010)
        self.assertIn("40003-40010:40003-40010/udp", port_args)

    @unittest.skipUnless(socket.has_ipv6, "IPv6 is unavailable")
    def test_udp_port_unavailable_when_ipv6_wildcard_listener_exists(self):
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as listener:
            if hasattr(socket, "IPV6_V6ONLY"):
                listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            listener.bind(("::", 0))
            port = listener.getsockname()[1]

            self.assertFalse(_is_port_available(port, "udp"))

    def test_prepare_neat_container_run_writes_port_map_and_paths(self):
        with TemporaryDirectory() as tmpdir:
            cert_file = Path(tmpdir) / ".sdk-latest" / "sdk-cert" / "neat-sdk.pem"
            key_file = Path(tmpdir) / ".sdk-latest" / "sdk-cert" / "neat-sdk-key.pem"
            with patch("sima_cli.sdk.neat._is_port_available", return_value=True), \
                 patch("sima_cli.sdk.neat._ensure_certificates", return_value=(cert_file, key_file)), \
                 patch("sima_cli.sdk.neat._detect_webrtc_host_ip", return_value="10.0.0.76"), \
                 patch.dict(os.environ, {"SIMA_CLI_HOME": str(Path(tmpdir) / ".sima-cli")}):
                config = prepare_neat_container_run(
                    tmpdir,
                    "sdk-latest",
                    yes_to_all=True,
                    noninteractive=True,
                    insight_video_channels=12,
                )
                token_cache_path = _code_ui_token_cache_path()

            port_map_path = Path(config.port_map_host_path)
            self.assertTrue(port_map_path.exists())
            self.assertFalse(token_cache_path.exists())
            with patch.dict(os.environ, {"SIMA_CLI_HOME": str(Path(tmpdir) / ".sima-cli")}):
                finalize_code_ui_auth(config)
            self.assertTrue(token_cache_path.exists())
            self.assertEqual(token_cache_path.stat().st_mode & 0o777, 0o600)
            self.assertIn("insight-config", config.config_host_dir)
            self.assertEqual((Path(config.config_host_dir) / "url-routing").read_text(), "direct\n")
            self.assertIn("sdk-cert", config.cert_host_dir)
            self.assertEqual(config.port_map["schema"], "sima.neat.port-map.v1")
            self.assertEqual(config.port_map["insightVideoChannels"], 12)
            self.assertEqual(config.port_map["cert"]["certFile"], "/sdk-cert/neat-sdk.pem")
            self.assertEqual(config.port_map["codeUIHttps"]["scheme"], "https")
            self.assertEqual(config.webrtc_host_ip, "10.0.0.76")
            self.assertTrue(config.code_ui_token)
            self.assertNotIn("token", config.port_map["codeUI"])
            persisted_port_map = json.loads(port_map_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted_port_map["insightVideoChannels"], 12)
            self.assertNotIn("token", persisted_port_map["codeUI"])
            token_cache = json.loads(token_cache_path.read_text(encoding="utf-8"))
            cached_code_ui = token_cache["containers"]["sdk-latest"]["codeUI"]
            self.assertEqual(cached_code_ui["host"], config.port_map["codeUIHttps"]["host"])
            self.assertEqual(cached_code_ui["token"], config.code_ui_token)
            self.assertEqual(
                cached_code_ui["url"],
                f"https://localhost:{config.port_map['codeUIHttps']['host']}/?tkn={config.code_ui_token}&folder=/workspace",
            )

    def test_existing_editor_detection_ignores_mutable_tag(self):
        from sima_cli.sdk.utils import _existing_container_has_code_server
        for running in (True, False):
            for backend in ("code-server", "openvscode"):
                with self.subTest(running=running, backend=backend), \
                     patch("sima_cli.sdk.utils.subprocess.run", return_value=Mock(
                         returncode=0, stdout=f"{str(running).lower()} sha256:original-image\n"
                     )) as inspect, \
                     patch("sima_cli.sdk.utils._container_code_ui_backend", return_value=backend) as live, \
                     patch("sima_cli.sdk.utils._image_has_code_server", return_value=backend == "code-server") as image:
                    self.assertEqual(_existing_container_has_code_server("retained-sdk"), backend == "code-server")
                    self.assertEqual(inspect.call_args.args[0][-1], "retained-sdk")
                    if running:
                        live.assert_called_once_with("retained-sdk")
                        image.assert_not_called()
                    else:
                        live.assert_not_called()
                        image.assert_called_once_with("sha256:original-image")

    def test_existing_editor_inspection_failure_does_not_fall_back_to_tag(self):
        from sima_cli.sdk.utils import _existing_container_has_code_server
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=Mock(returncode=1, stdout="")), \
             patch("sima_cli.sdk.utils._image_has_code_server") as image:
            with self.assertRaisesRegex(RuntimeError, "Cannot inspect"):
                _existing_container_has_code_server("retained-sdk")
        image.assert_not_called()

    def test_image_code_server_probe_requires_success(self):
        from sima_cli.sdk.utils import _image_has_code_server
        for status in (0, 1, 125):
            with self.subTest(status=status), patch(
                "sima_cli.sdk.utils.subprocess.run", return_value=Mock(returncode=status)
            ) as run:
                self.assertEqual(_image_has_code_server("sdk:test"), status == 0)
                self.assertEqual(run.call_args.args[0], [
                    "docker", "run", "--rm", "--network", "none", "--entrypoint", "sh",
                    "sdk:test", "-c", "test -x /opt/code-server/bin/code-server",
                ])

    def test_passwordless_neat_container_environment(self):
        for no_insight in (False, True):
            with self.subTest(no_insight=no_insight), TemporaryDirectory() as tmpdir:
                with patch("sima_cli.sdk.neat._is_port_available", return_value=True), \
                     patch("sima_cli.sdk.neat._ensure_certificates", return_value=(Path(tmpdir) / "cert", Path(tmpdir) / "key")), \
                     patch("sima_cli.sdk.neat._detect_webrtc_host_ip", return_value="127.0.0.1"), \
                     patch("sima_cli.sdk.neat._generate_code_ui_token") as generate, \
                     patch("sima_cli.sdk.neat._write_code_ui_token_cache") as cache:
                    config = prepare_neat_container_run(
                        tmpdir, "sdk-latest", no_insight=no_insight,
                        code_server_without_password=True,
                    )
                generate.assert_not_called()
                cache.assert_not_called()
                self.assertEqual(config.code_ui_token, "")
                cmd = []
                append_neat_docker_args(cmd, config)
                self.assertIn("CODE_SERVER_WITHOUT_PASSWORD=1", cmd)
                self.assertFalse(any(arg.startswith(("OPENVSCODE_SERVER_TOKEN=", "CODE_SERVER_PASSWORD=")) for arg in cmd))

    def test_passwordless_binds_only_editor_ports_to_loopback(self):
        for passwordless in (False, True):
            with self.subTest(passwordless=passwordless), TemporaryDirectory() as tmpdir:
                with patch("sima_cli.sdk.neat._is_port_available", return_value=True), \
                     patch("sima_cli.sdk.neat._ensure_certificates", return_value=(Path(tmpdir) / "cert", Path(tmpdir) / "key")), \
                     patch("sima_cli.sdk.neat._detect_webrtc_host_ip", return_value="127.0.0.1"):
                    config = prepare_neat_container_run(
                        tmpdir, "sdk-latest", code_server_without_password=passwordless,
                    )
                # Exercise remapped host ports as well as the default container ports.
                for index, name in enumerate(("codeUI", "codeUIHttps")):
                    entry = config.port_map[name]
                    old_mapping = f"{entry['host']}:{entry['container']}/tcp"
                    entry["host"] = 23000 + index
                    config.port_args[config.port_args.index(old_mapping)] = f"{entry['host']}:{entry['container']}/tcp"
                cmd = []
                append_neat_docker_args(cmd, config)
                mappings = [cmd[i + 1] for i, value in enumerate(cmd) if value == "-p"]
                editor = {"23000:9999/tcp", "23001:10000/tcp"}
                expected = [
                    f"127.0.0.1:{mapping}" if passwordless and mapping in editor else mapping
                    for mapping in config.port_args
                ]
                self.assertEqual(mappings, expected)
                if passwordless:
                    for mapping in editor:
                        self.assertNotIn(mapping, mappings)
                        self.assertIn(f"127.0.0.1:{mapping}", mappings)

    def test_setup_passwordless_flag_and_environment(self):
        for args, env, expected in (
            (["--code-server-without-password"], {}, True),
            ([], {"CODE_SERVER_WITHOUT_PASSWORD": "1"}, True),
            ([], {"CODE_SERVER_WITHOUT_PASSWORD": "0"}, False),
            ([], {"CODE_SERVER_WITHOUT_PASSWORD": ""}, False),
        ):
            with self.subTest(args=args, env=env), \
                 patch("sima_cli.sdk.commands.check_and_start_docker"), \
                 patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
                result = CliRunner().invoke(sdk, ["setup", *args], env=env)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(setup_start.call_args.kwargs["code_server_without_password"], expected)

    def test_prepare_neat_container_run_accepts_no_insight(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.neat._is_port_available", return_value=True), \
                 patch("sima_cli.sdk.neat._ensure_certificates") as certs, \
                 patch("sima_cli.sdk.neat._detect_webrtc_host_ip") as webrtc:
                config = prepare_neat_container_run(
                    tmpdir,
                    "sdk-latest",
                    yes_to_all=True,
                    noninteractive=True,
                    no_insight=True,
                )

            self.assertNotIn("mainUI", config.port_map)
            self.assertNotIn("codeUI", config.port_map)
            self.assertNotIn("videoUI", config.port_map)
            self.assertNotIn("rtsp", config.port_map)
            self.assertNotIn("webSSH", config.port_map)
            self.assertEqual(config.port_args, [])
            self.assertEqual(config.config_host_dir, "")
            self.assertEqual(config.cert_host_dir, "")
            self.assertEqual(config.port_map_host_path, "")
            certs.assert_not_called()
            webrtc.assert_not_called()

    def test_finalize_code_server_credentials_uses_password_and_clean_url(self):
        with TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"SIMA_CLI_HOME": str(Path(tmpdir) / ".sima-cli")}):
            config = NeatRunConfig(
                port_map={"codeUI": {"host": 9999}},
                port_args=[],
                config_host_dir="",
                cert_host_dir="",
                port_map_host_path="",
                cert_file_host_path="",
                key_file_host_path="",
                code_ui_token="secret-password",
                code_ui_backend="code-server",
                code_ui_container_name="sdk-latest",
                code_ui_base_url="https://localhost:10000",
            )

            finalize_code_ui_auth(config)

            cache = json.loads(_code_ui_token_cache_path().read_text(encoding="utf-8"))
            code_ui = cache["containers"]["sdk-latest"]["codeUI"]
            self.assertEqual(code_ui["backend"], "code-server")
            self.assertEqual(code_ui["password"], "secret-password")
            self.assertEqual(code_ui["url"], "https://localhost:10000/?folder=/workspace")
            self.assertNotIn("token", code_ui)
            self.assertNotIn("secret-password", code_ui["url"])

    def test_prepare_neat_container_run_minimal_skips_insight_certificates(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.neat._ensure_certificates") as certs, \
                 patch("sima_cli.sdk.neat._detect_webrtc_host_ip") as webrtc:
                config = prepare_neat_container_run(
                    tmpdir,
                    "sdk-latest",
                    yes_to_all=True,
                    noninteractive=True,
                    minimal=True,
                )

            self.assertEqual(config.port_args, [])
            self.assertEqual(config.config_host_dir, "")
            self.assertEqual(config.cert_host_dir, "")
            self.assertEqual(config.port_map_host_path, "")
            self.assertEqual(config.webrtc_host_ip, "")
            certs.assert_not_called()
            webrtc.assert_not_called()

    def test_mkcert_missing_noninteractive_accepts_default_install(self):
        with patch("sima_cli.sdk.neat.platform.system", return_value="Darwin"), \
             patch("sima_cli.sdk.neat.shutil.which", side_effect=["/opt/homebrew/bin/brew", "/opt/homebrew/bin/mkcert"]), \
             patch("sima_cli.sdk.neat._run_install_command") as install, \
             patch("builtins.input", side_effect=AssertionError("should not prompt")):
            mkcert = _install_mkcert(yes_to_all=False, noninteractive=True)

        self.assertEqual(mkcert, "/opt/homebrew/bin/mkcert")
        install.assert_called_once_with(["brew", "install", "mkcert"])

    def test_mkcert_linux_ubuntu_2004_enables_universe_before_install(self):
        def which(name):
            return {
                "add-apt-repository": "/usr/bin/add-apt-repository",
                "mkcert": "/usr/bin/mkcert",
            }.get(name)

        with patch("sima_cli.sdk.neat.platform.system", return_value="Linux"), \
             patch("sima_cli.sdk.neat._is_wsl", return_value=False), \
             patch("sima_cli.sdk.neat._os_release_ids", return_value={"ubuntu", "debian"}), \
             patch("sima_cli.sdk.neat._os_release_value", return_value="20.04"), \
             patch("sima_cli.sdk.neat.shutil.which", side_effect=which), \
             patch("sima_cli.sdk.neat._run_install_command") as install, \
             patch("builtins.input", side_effect=AssertionError("should not prompt")):
            mkcert = _install_mkcert(yes_to_all=False, noninteractive=True)

        self.assertEqual(mkcert, "/usr/bin/mkcert")
        self.assertEqual(
            [call.args[0] for call in install.call_args_list],
            [
                ["sudo", "add-apt-repository", "-y", "universe"],
                ["sudo", "apt-get", "update"],
                ["sudo", "apt-get", "install", "-y", "mkcert", "libnss3-tools"],
            ],
        )

    def test_mkcert_linux_ubuntu_2004_installs_add_apt_repository_when_missing(self):
        def which(name):
            return "/usr/bin/mkcert" if name == "mkcert" else None

        with patch("sima_cli.sdk.neat.platform.system", return_value="Linux"), \
             patch("sima_cli.sdk.neat._is_wsl", return_value=False), \
             patch("sima_cli.sdk.neat._os_release_ids", return_value={"ubuntu", "debian"}), \
             patch("sima_cli.sdk.neat._os_release_value", return_value="20.04"), \
             patch("sima_cli.sdk.neat.shutil.which", side_effect=which), \
             patch("sima_cli.sdk.neat._run_install_command") as install, \
             patch("builtins.input", side_effect=AssertionError("should not prompt")):
            mkcert = _install_mkcert(yes_to_all=False, noninteractive=True)

        self.assertEqual(mkcert, "/usr/bin/mkcert")
        self.assertEqual(
            [call.args[0] for call in install.call_args_list],
            [
                ["sudo", "apt-get", "update"],
                ["sudo", "apt-get", "install", "-y", "software-properties-common"],
                ["sudo", "add-apt-repository", "-y", "universe"],
                ["sudo", "apt-get", "update"],
                ["sudo", "apt-get", "install", "-y", "mkcert", "libnss3-tools"],
            ],
        )

    def test_mkcert_linux_newer_ubuntu_does_not_enable_universe(self):
        with patch("sima_cli.sdk.neat.platform.system", return_value="Linux"), \
             patch("sima_cli.sdk.neat._is_wsl", return_value=False), \
             patch("sima_cli.sdk.neat._os_release_ids", return_value={"ubuntu", "debian"}), \
             patch("sima_cli.sdk.neat._os_release_value", return_value="22.04"), \
             patch("sima_cli.sdk.neat.shutil.which", return_value="/usr/bin/mkcert"), \
             patch("sima_cli.sdk.neat._run_install_command") as install, \
             patch("builtins.input", side_effect=AssertionError("should not prompt")):
            mkcert = _install_mkcert(yes_to_all=False, noninteractive=True)

        self.assertEqual(mkcert, "/usr/bin/mkcert")
        self.assertEqual(
            [call.args[0] for call in install.call_args_list],
            [
                ["sudo", "apt-get", "update"],
                ["sudo", "apt-get", "install", "-y", "mkcert", "libnss3-tools"],
            ],
        )

    def test_mkcert_linux_debian_does_not_enable_ubuntu_universe(self):
        with patch("sima_cli.sdk.neat.platform.system", return_value="Linux"), \
             patch("sima_cli.sdk.neat._is_wsl", return_value=False), \
             patch("sima_cli.sdk.neat._os_release_ids", return_value={"debian"}), \
             patch("sima_cli.sdk.neat._os_release_value", return_value="12"), \
             patch("sima_cli.sdk.neat.shutil.which", return_value="/usr/bin/mkcert"), \
             patch("sima_cli.sdk.neat._run_install_command") as install, \
             patch("builtins.input", side_effect=AssertionError("should not prompt")):
            mkcert = _install_mkcert(yes_to_all=False, noninteractive=True)

        self.assertEqual(mkcert, "/usr/bin/mkcert")
        self.assertEqual(
            [call.args[0] for call in install.call_args_list],
            [
                ["sudo", "apt-get", "update"],
                ["sudo", "apt-get", "install", "-y", "mkcert", "libnss3-tools"],
            ],
        )

    def test_ensure_certificates_falls_back_when_mkcert_install_fails(self):
        with TemporaryDirectory() as tmpdir:
            cert_dir = Path(tmpdir)
            with patch("sima_cli.sdk.neat._ensure_mkcert", return_value="/usr/bin/mkcert"), \
                 patch("sima_cli.sdk.neat._collect_cert_hosts", return_value=["localhost", "127.0.0.1"]), \
                 patch(
                     "sima_cli.sdk.neat.subprocess.run",
                     side_effect=[
                         subprocess.CalledProcessError(1, ["/usr/bin/mkcert", "-install"]),
                         Mock(returncode=0),
                     ],
                 ) as run, \
                 patch("sima_cli.sdk.neat.shutil.which", return_value="/usr/bin/openssl"):
                cert_file, key_file = _ensure_certificates(
                    cert_dir,
                    devkit_env=None,
                    yes_to_all=True,
                    noninteractive=False,
                )

        self.assertEqual(cert_file, cert_dir / "neat-sdk.pem")
        self.assertEqual(key_file, cert_dir / "neat-sdk-key.pem")
        self.assertEqual(run.call_args_list[0].args[0], ["/usr/bin/mkcert", "-install"])
        openssl_cmd = run.call_args_list[1].args[0]
        self.assertEqual(openssl_cmd[:6], ["/usr/bin/openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048"])
        self.assertIn("subjectAltName=DNS:localhost,IP:127.0.0.1", openssl_cmd)

    def test_ensure_certificates_falls_back_when_mkcert_auto_install_requires_sudo(self):
        with TemporaryDirectory() as tmpdir:
            cert_dir = Path(tmpdir)
            with patch("sima_cli.sdk.neat._ensure_mkcert", side_effect=subprocess.CalledProcessError(1, ["sudo", "apt-get", "update"])), \
                 patch("sima_cli.sdk.neat._collect_cert_hosts", return_value=["localhost", "127.0.0.1"]), \
                 patch("sima_cli.sdk.neat.shutil.which", return_value="/usr/bin/openssl"), \
                 patch("sima_cli.sdk.neat.subprocess.run", return_value=Mock(returncode=0)) as run, \
                 patch("sima_cli.sdk.neat.click.secho") as secho:
                cert_file, key_file = _ensure_certificates(
                    cert_dir,
                    devkit_env=None,
                    yes_to_all=True,
                    noninteractive=False,
                )

        self.assertEqual(cert_file, cert_dir / "neat-sdk.pem")
        self.assertEqual(key_file, cert_dir / "neat-sdk-key.pem")
        openssl_cmd = run.call_args.args[0]
        self.assertEqual(openssl_cmd[:6], ["/usr/bin/openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048"])
        self.assertIn("subjectAltName=DNS:localhost,IP:127.0.0.1", openssl_cmd)
        self.assertIn("Falling back to a self-signed certificate", secho.call_args.args[0])

    def test_generate_self_signed_cert_requires_openssl(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.neat.shutil.which", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "openssl is not available"):
                    _generate_self_signed_cert(
                        Path(tmpdir) / "neat-sdk.pem",
                        Path(tmpdir) / "neat-sdk-key.pem",
                        ["localhost"],
                    )

    def test_docker_port_collision_detection(self):
        self.assertTrue(is_docker_port_collision_error("Bind for 0.0.0.0:9900 failed: port is already allocated"))
        self.assertTrue(is_docker_port_collision_error("listen udp 0.0.0.0:9000: bind: address already in use"))
        self.assertFalse(is_docker_port_collision_error("image not found"))

    def test_reserved_ports_from_neat_port_map_extracts_tcp_and_udp_mappings(self):
        port_map = {
            "schema": "sima.neat.port-map.v1",
            "mainUI": {"protocol": "tcp", "host": 9900, "container": 9900},
            "codeUI": {"protocol": "tcp", "host": 9999, "container": 9999},
            "codeUIHttps": {"protocol": "tcp", "host": 10000, "container": 10000, "scheme": "https"},
            "videoUDP": {
                "protocol": "udp",
                "containerStart": 9000,
                "containerEnd": 9079,
                "hostStart": 18000,
                "hostEnd": 18079,
            },
            "rtsp": {"tcp": {"host": 8554, "container": 8554}},
        }

        reserved = reserved_ports_from_neat_port_map(port_map)

        self.assertIn(("tcp", 9900), reserved)
        self.assertIn(("tcp", 9999), reserved)
        self.assertIn(("tcp", 10000), reserved)
        self.assertIn(("tcp", 8554), reserved)
        self.assertIn(("udp", 18000), reserved)
        self.assertIn(("udp", 18079), reserved)
        self.assertNotIn(("udp", 17999), reserved)
        self.assertNotIn(("udp", 18080), reserved)

    def test_sdk_2_1_3_openvscode_summary_keeps_token_url_contract(self):
        config = NeatRunConfig(
            port_map={
                "schema": "sima.neat.port-map.v1",
                "mainUI": {"protocol": "tcp", "host": 24031, "container": 9900},
                "codeUI": {"protocol": "tcp", "host": 21333, "container": 9999},
                "codeUIHttps": {"protocol": "tcp", "host": 20786, "container": 10000, "scheme": "https"},
                "videoUI": {"protocol": "tcp", "host": 20907, "container": 8081},
            },
            port_args=[],
            config_host_dir="/tmp/insight-config",
            cert_host_dir="/tmp/sdk-cert",
            port_map_host_path="/tmp/insight-config/port-map.json",
            cert_file_host_path="/tmp/sdk-cert/neat-sdk.pem",
            key_file_host_path="/tmp/sdk-cert/neat-sdk-key.pem",
            webrtc_host_ip="10.0.0.23",
            code_ui_token="code-token",
            code_ui_backend="openvscode",
            code_ui_container_name="ghcr.io-sima-neat-sdk-v2.1.3.1",
        )

        with patch("builtins.print") as mock_print, \
             patch("sima_cli.sdk.neat._detect_browser_host_ip", return_value="192.168.76.4"), \
             patch("sima_cli.sdk.neat.webbrowser.get", return_value=object()) as browser_get, \
             patch("sima_cli.sdk.neat._wait_for_code_ui", return_value=True), \
             patch("sima_cli.sdk.neat.webbrowser.open", return_value=True) as browser_open, \
             patch("sima_cli.sdk.neat.console.print") as console_print:
            print_neat_setup_summary(config)

        printed = "\n".join(str(call.args[0]) for call in mock_print.call_args_list)
        code_url = "https://192.168.76.4:20786/?tkn=code-token&folder=/workspace"
        self.assertIn("Name       | Endpoint / Value", printed)
        self.assertIn("mainUI     | https://192.168.76.4:24031", printed)
        self.assertIn(f"codeUI     | {code_url}", printed)
        self.assertNotIn("codeUIPassword", printed)
        self.assertIn("codeUIHttp | http://192.168.76.4:21333", printed)
        self.assertIn("videoUI    | https://192.168.76.4:20907", printed)
        self.assertIn("iceHost    | 10.0.0.23", printed)
        self.assertIn("Note: Use the shown host IP for remote access, or replace it with localhost/127.0.0.1 for local access.", printed)
        browser_get.assert_called_once()
        browser_open.assert_called_once_with(code_url)
        console_print.assert_called_once()
        panel_text = str(console_print.call_args.args[0].renderable)
        self.assertIn(code_url, panel_text)
        self.assertIn("Do not share this URL", panel_text)

    def test_print_neat_setup_summary_falls_back_to_localhost(self):
        config = NeatRunConfig(
            port_map={
                "schema": "sima.neat.port-map.v1",
                "codeUI": {"protocol": "tcp", "host": 21333, "container": 9999},
                "codeUIHttps": {"protocol": "tcp", "host": 20786, "container": 10000, "scheme": "https"},
            },
            port_args=[],
            config_host_dir="",
            cert_host_dir="/tmp/sdk-cert",
            port_map_host_path="",
            cert_file_host_path="",
            key_file_host_path="",
            code_ui_token="code-token",
        )

        with patch("builtins.print") as mock_print, \
             patch("sima_cli.sdk.neat._detect_browser_host_ip", return_value="localhost"), \
             patch("sima_cli.sdk.neat.webbrowser.get", return_value=object()), \
             patch("sima_cli.sdk.neat._wait_for_code_ui", return_value=True), \
             patch("sima_cli.sdk.neat.webbrowser.open", return_value=False) as browser_open, \
             patch("sima_cli.sdk.neat.console.print") as console_print:
            print_neat_setup_summary(config)

        printed = "\n".join(str(call.args[0]) for call in mock_print.call_args_list)
        code_url = "https://localhost:20786/?tkn=code-token&folder=/workspace"
        self.assertIn(f"codeUI     | {code_url}", printed)
        self.assertIn("Note: Use localhost for local access, or replace it with this machine's external IP/DNS name for remote access.", printed)
        browser_open.assert_called_once_with(code_url)
        panel_text = str(console_print.call_args.args[0].renderable)
        self.assertIn("Open this URL in your browser.", panel_text)

    def test_print_neat_setup_summary_uses_code_server_password_contract(self):
        config = NeatRunConfig(
            port_map={
                "codeUI": {"protocol": "tcp", "host": 21333, "container": 9999},
                "codeUIHttps": {"protocol": "tcp", "host": 20786, "container": 10000, "scheme": "https"},
            },
            port_args=[],
            config_host_dir="",
            cert_host_dir="/tmp/sdk-cert",
            port_map_host_path="",
            cert_file_host_path="",
            key_file_host_path="",
            code_ui_token="code-password",
            code_ui_backend="code-server",
        )

        with patch("builtins.print") as mock_print, \
             patch("sima_cli.sdk.neat._detect_browser_host_ip", return_value="localhost"), \
             patch("sima_cli.sdk.neat.webbrowser.get", return_value=object()), \
             patch("sima_cli.sdk.neat._wait_for_code_ui", return_value=True), \
             patch("sima_cli.sdk.neat.webbrowser.open", return_value=True) as browser_open, \
             patch("sima_cli.sdk.neat.console.print") as console_print:
            print_neat_setup_summary(config)

        clean_url = "https://localhost:20786/?folder=/workspace"
        printed = "\n".join(str(call.args[0]) for call in mock_print.call_args_list)
        self.assertIn(f"codeUI         | {clean_url}", printed)
        self.assertIn("codeUIPassword | code-password", printed)
        self.assertNotIn("code-password", clean_url)
        browser_open.assert_called_once_with(clean_url)
        panel_text = str(console_print.call_args.args[0].renderable)
        self.assertIn(clean_url, panel_text)
        self.assertIn("Password:", panel_text)
        self.assertIn("code-password", panel_text)
        self.assertNotIn("tkn=", panel_text)
        self.assertIn("Enter this password when code-server prompts you.", panel_text)
        self.assertIn("Run neat inside the SDK", panel_text)

    def test_passwordless_summary_probes_and_opens_localhost_only_for_editor(self):
        for https in (False, True):
            with self.subTest(https=https):
                config = NeatRunConfig(
                    port_map={
                        "codeUI": {"protocol": "tcp", "host": 21333, "container": 9999},
                        "codeUIHttps": {"protocol": "tcp", "host": 20786, "container": 10000, "scheme": "https"},
                        "mainUI": {"host": 24031},
                        "videoUI": {"host": 20907},
                        "edgematicStudio": {"host": 8088},
                    },
                    port_args=[], config_host_dir="", cert_host_dir="/tmp/sdk-cert" if https else "",
                    port_map_host_path="", cert_file_host_path="", key_file_host_path="",
                    code_ui_backend="code-server", code_server_without_password=True,
                )
                with patch("builtins.print") as output, \
                     patch("sima_cli.sdk.neat._detect_browser_host_ip", return_value="192.168.76.4"), \
                     patch("sima_cli.sdk.neat.webbrowser.get", return_value=object()), \
                     patch("sima_cli.sdk.neat._wait_for_code_ui", return_value=True) as wait, \
                     patch("sima_cli.sdk.neat.webbrowser.open", return_value=True) as browser, \
                     patch("sima_cli.sdk.neat.console.print"):
                    print_neat_setup_summary(config)
                scheme = "https" if https else "http"
                port = 20786 if https else 21333
                url = f"{scheme}://localhost:{port}/?folder=/workspace"
                wait.assert_called_once_with(url)
                browser.assert_called_once_with(url)
                printed = "\n".join(str(call.args[0]) for call in output.call_args_list)
                self.assertIn(url, printed)
                self.assertIn("http://localhost:21333", printed)
                self.assertNotIn("192.168.76.4:21333", printed)
                self.assertNotIn("192.168.76.4:20786", printed)
                self.assertIn(f"{scheme}://192.168.76.4:24031", printed)
                self.assertIn(f"{scheme}://192.168.76.4:20907", printed)
                self.assertIn("http://192.168.76.4:8088", printed)
                self.assertIn("use the authenticated gateway for remote editor access", printed)

    def test_detect_browser_host_prefers_physical_ip_over_vpn(self):
        with patch("sima_cli.sdk.neat._collect_physical_ipv4s_for_certs", return_value=["192.168.76.4"]), \
             patch("sima_cli.sdk.neat.get_local_ip_candidates", return_value=[("utun4", "172.16.1.254")]):
            self.assertEqual(_detect_browser_host_ip(), "192.168.76.4")

    def test_detect_browser_host_filters_tunnel_candidates(self):
        with patch("sima_cli.sdk.neat._collect_physical_ipv4s_for_certs", return_value=[]), \
             patch(
                 "sima_cli.sdk.neat.get_local_ip_candidates",
                 return_value=[("utun4", "172.16.1.254"), ("en0", "192.168.76.4")],
             ):
            self.assertEqual(_detect_browser_host_ip(), "192.168.76.4")

    def test_detect_browser_host_falls_back_to_localhost_without_physical_ip(self):
        with patch("sima_cli.sdk.neat._collect_physical_ipv4s_for_certs", return_value=[]), \
             patch("sima_cli.sdk.neat.get_local_ip_candidates", return_value=[("utun4", "172.16.1.254")]):
            self.assertEqual(_detect_browser_host_ip(), "localhost")

    def test_print_neat_setup_summary_lists_edgematic_studio_and_terminal_caveat(self):
        config = NeatRunConfig(
            port_map={
                "mainUI": {"protocol": "tcp", "host": 9900, "container": 9900},
                "edgematicStudio": {"protocol": "tcp", "host": 18500, "container": 8088},
            },
            port_args=[],
            config_host_dir="",
            cert_host_dir="",
            port_map_host_path="",
            cert_file_host_path="",
            key_file_host_path="",
        )
        config.code_ui_supported = False
        config.edgematic_studio_installed = True

        with patch("sima_cli.sdk.neat._detect_browser_host_ip", return_value="localhost"), \
             patch("sima_cli.sdk.neat._open_code_ui_if_browser_available", return_value=False), \
             patch("builtins.print") as printed:
            print_neat_setup_summary(config)

        output = "\n".join(str(call.args[0]) for call in printed.call_args_list if call.args)
        self.assertIn("edgematicStudio | http://localhost:18500", output)
        # The deferred terminal ports are stated, not silently broken.
        self.assertIn("8761-8770", output)

    def test_print_neat_setup_summary_marks_edgematic_studio_port_published_when_not_installed(self):
        config = NeatRunConfig(
            port_map={
                "mainUI": {"protocol": "tcp", "host": 9900, "container": 9900},
                "edgematicStudio": {"protocol": "tcp", "host": 8088, "container": 8088},
            },
            port_args=[],
            config_host_dir="",
            cert_host_dir="",
            port_map_host_path="",
            cert_file_host_path="",
            key_file_host_path="",
        )
        config.code_ui_supported = False
        config.edgematic_studio_installed = False

        with patch("sima_cli.sdk.neat._detect_browser_host_ip", return_value="localhost"), \
             patch("sima_cli.sdk.neat._open_code_ui_if_browser_available", return_value=False), \
             patch("builtins.print") as printed:
            print_neat_setup_summary(config)

        output = "\n".join(str(call.args[0]) for call in printed.call_args_list if call.args)
        # --edgematic-studio-port published the mapping for a hand-rolled install, so
        # name it — but do not promise a live URL, nor warn about a terminal nothing serves.
        self.assertIn("http://localhost:8088 (port published; Studio not installed)", output)
        self.assertNotIn("8761-8770", output)

    def test_print_neat_setup_summary_shows_edgematic_studio_panel_only_when_installed(self):
        for installed in (True, False):
            config = NeatRunConfig(
                port_map={"edgematicStudio": {"protocol": "tcp", "host": 18500, "container": 8088}},
                port_args=[],
                config_host_dir="",
                cert_host_dir="",
                port_map_host_path="",
                cert_file_host_path="",
                key_file_host_path="",
            )
            config.code_ui_supported = False
            config.edgematic_studio_installed = installed

            with self.subTest(installed=installed), \
                 patch("sima_cli.sdk.neat._detect_browser_host_ip", return_value="10.0.0.5"), \
                 patch("sima_cli.sdk.neat._open_code_ui_if_browser_available", return_value=False), \
                 patch("sima_cli.sdk.neat.console.print") as console_print, \
                 patch("builtins.print"):
                print_neat_setup_summary(config)

                panels = [
                    call.args[0] for call in console_print.call_args_list
                    if call.args and getattr(call.args[0], "title", None) == "Edgematic Studio"
                ]
                if not installed:
                    self.assertEqual(panels, [])
                    continue
                self.assertEqual(len(panels), 1)
                body = str(panels[0].renderable)
                self.assertIn("http://10.0.0.5:18500", body)
                # Nothing restarts Studio with the container.
                self.assertIn("activate-edgematic-studio", body)

    def test_print_neat_setup_summary_omits_edgematic_studio_terminal_caveat_when_absent(self):
        config = NeatRunConfig(
            port_map={"mainUI": {"protocol": "tcp", "host": 9900, "container": 9900}},
            port_args=[],
            config_host_dir="",
            cert_host_dir="",
            port_map_host_path="",
            cert_file_host_path="",
            key_file_host_path="",
        )
        config.code_ui_supported = False

        with patch("sima_cli.sdk.neat._detect_browser_host_ip", return_value="localhost"), \
             patch("sima_cli.sdk.neat._open_code_ui_if_browser_available", return_value=False), \
             patch("builtins.print") as printed:
            print_neat_setup_summary(config)

        output = "\n".join(str(call.args[0]) for call in printed.call_args_list if call.args)
        self.assertNotIn("8761-8770", output)
        self.assertNotIn("edgematicStudio", output)

    def test_print_neat_setup_summary_omits_code_ui_when_not_supported(self):
        config = NeatRunConfig(
            port_map={
                "schema": "sima.neat.port-map.v1",
                "mainUI": {"protocol": "tcp", "host": 24031, "container": 9900},
                "codeUI": {"protocol": "tcp", "host": 21333, "container": 9999},
                "codeUIHttps": {"protocol": "tcp", "host": 20786, "container": 10000, "scheme": "https"},
            },
            port_args=[],
            config_host_dir="/tmp/insight-config",
            cert_host_dir="/tmp/sdk-cert",
            port_map_host_path="/tmp/insight-config/port-map.json",
            cert_file_host_path="/tmp/sdk-cert/neat-sdk.pem",
            key_file_host_path="/tmp/sdk-cert/neat-sdk-key.pem",
            webrtc_host_ip="10.0.0.23",
            code_ui_token="code-token",
            code_ui_supported=False,
        )

        with patch("builtins.print") as mock_print, \
             patch("sima_cli.sdk.neat._detect_browser_host_ip", return_value="192.168.76.4"), \
             patch("sima_cli.sdk.neat.webbrowser.open") as browser_open, \
             patch("sima_cli.sdk.neat.console.print") as console_print:
            print_neat_setup_summary(config)

        printed = "\n".join(str(call.args[0]) for call in mock_print.call_args_list)
        self.assertIn("mainUI", printed)
        self.assertIn("https://192.168.76.4:24031", printed)
        self.assertIn("iceHost | 10.0.0.23", printed)
        self.assertNotIn("codeUI", printed)
        self.assertNotIn("codeUIHttp", printed)
        browser_open.assert_not_called()
        console_print.assert_not_called()

    def test_start_neat_container_mounts_workspace_directly(self):
        with TemporaryDirectory() as tmpdir:
            neat_config = NeatRunConfig(
                port_map={
                    "schema": "sima.neat.port-map.v1",
                    "mainUI": {"protocol": "tcp", "host": 9900, "container": 9900},
                    "codeUI": {"protocol": "tcp", "host": 9999, "container": 9999},
                    "codeUIHttps": {"protocol": "tcp", "host": 10000, "container": 10000, "scheme": "https"},
                    "videoUI": {"protocol": "tcp", "host": 8081, "container": 8081},
                    "webSSH": {"protocol": "tcp", "host": 8022, "container": 8022},
                    "rtsp": {"tcp": {"host": 8554, "container": 8554}},
                    "videoUDP": {"protocol": "udp", "containerStart": 9000, "containerEnd": 9079, "hostStart": 9000, "hostEnd": 9079},
                    "metadataUDP": {"protocol": "udp", "containerStart": 9100, "containerEnd": 9179, "hostStart": 9100, "hostEnd": 9179},
                    "webRTC": {"protocol": "udp", "containerStart": 40000, "containerEnd": 40199, "hostStart": 40000, "hostEnd": 40199},
                    "cert": {"mount": "/sdk-cert", "certFile": "/sdk-cert/neat-sdk.pem", "keyFile": "/sdk-cert/neat-sdk-key.pem"},
                },
                port_args=[
                    "9900:9900/tcp",
                    "9999:9999/tcp",
                    "10000:10000/tcp",
                    "8081:8081/tcp",
                    "8022:8022/tcp",
                    "8554:8554/tcp",
                    "9000-9079:9000-9079/udp",
                    "9100-9179:9100-9179/udp",
                    "40000-40199:40000-40199/udp",
                ],
                config_host_dir=f"{tmpdir}/.ghcr.io-sima-neat-sdk-feature-devkit-sync-latest/insight-config",
                cert_host_dir=f"{tmpdir}/.ghcr.io-sima-neat-sdk-feature-devkit-sync-latest/sdk-cert",
                port_map_host_path=f"{tmpdir}/.ghcr.io-sima-neat-sdk-feature-devkit-sync-latest/insight-config/neat-port-map.json",
                cert_file_host_path=f"{tmpdir}/.ghcr.io-sima-neat-sdk-feature-devkit-sync-latest/sdk-cert/neat-sdk.pem",
                key_file_host_path=f"{tmpdir}/.ghcr.io-sima-neat-sdk-feature-devkit-sync-latest/sdk-cert/neat-sdk-key.pem",
                webrtc_host_ip="10.0.0.76",
                code_ui_token="code-token",
            )
            docker_result = Mock(returncode=0, stdout="container-id\n", stderr="")
            with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.utils.os.makedirs"), \
                 patch("sima_cli.sdk.utils.configure_container"), \
                 patch("sima_cli.sdk.utils.detect_current_user", return_value=("devuser", 1000, 1000)), \
                 patch("sima_cli.sdk.neat.prepare_neat_container_run", return_value=neat_config), \
                 patch("sima_cli.sdk.neat.print_neat_setup_summary"), \
                 patch("sima_cli.sdk.utils.subprocess.run", return_value=docker_result) as run:
                start_docker_container(
                    uid=1000,
                    gid=1000,
                    port=0,
                    workspace=tmpdir,
                    image="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest",
                )

        docker_cmd = _last_docker_run_command(run)
        self.assertNotIn("--user=1000:1000", docker_cmd)
        self.assertIn(f"{tmpdir}:/home/docker/sima-cli/", docker_cmd)
        self.assertIn(f"{tmpdir}:/workspace", docker_cmd)
        self.assertIn("--label", docker_cmd)
        self.assertIn(
            'devcontainer.metadata=[{"remoteUser":"devuser","workspaceFolder":"/workspace"}]',
            docker_cmd,
        )
        self.assertIn("OPENVSCODE_SERVER_USER=devuser", docker_cmd)
        self.assertIn("OPENVSCODE_SERVER_EXTENSIONS_DIR=/home/devuser/.openvscode-server/extensions", docker_cmd)
        self.assertIn("OPENVSCODE_WORKSPACE=/workspace", docker_cmd)
        self.assertIn("CODE_SERVER_USER=devuser", docker_cmd)
        self.assertIn("CODE_SERVER_EXTENSIONS_DIR=/home/devuser/.local/share/code-server/extensions", docker_cmd)
        self.assertIn("CODE_SERVER_WORKSPACE=/workspace", docker_cmd)
        self.assertIn("CODE_SERVER_PASSWORD=code-token", docker_cmd)
        self.assertIn("CODE_SERVER_CERT=/sdk-cert/neat-sdk.pem", docker_cmd)
        self.assertIn("CODE_SERVER_CERT_KEY=/sdk-cert/neat-sdk-key.pem", docker_cmd)
        self.assertIn("CODE_SERVER_HTTPS_PORT=10000", docker_cmd)
        self.assertIn("OPENVSCODE_SERVER_TOKEN=code-token", docker_cmd)
        self.assertIn("OPENVSCODE_SERVER_CERT=/sdk-cert/neat-sdk.pem", docker_cmd)
        self.assertIn("OPENVSCODE_SERVER_CERT_KEY=/sdk-cert/neat-sdk-key.pem", docker_cmd)
        self.assertIn("OPENVSCODE_SERVER_HTTPS_PORT=10000", docker_cmd)
        self.assertIn(f"{tmpdir}/.ghcr.io-sima-neat-sdk-feature-devkit-sync-latest/logs/supervisor:/var/log/supervisor", docker_cmd)
        for mapping in (
            "9900:9900/tcp",
            "9999:9999/tcp",
            "10000:10000/tcp",
            "8081:8081/tcp",
            "8022:8022/tcp",
            "8554:8554/tcp",
            "9000-9079:9000-9079/udp",
            "9100-9179:9100-9179/udp",
            "40000-40199:40000-40199/udp",
        ):
            self.assertIn(mapping, docker_cmd)
        self.assertIn("-e", docker_cmd)
        self.assertIn("MTX_RTSPTRANSPORTS=tcp", docker_cmd)
        self.assertIn("CONTAINER_HOST_IP=10.0.0.76", docker_cmd)
        self.assertIn(f"{neat_config.config_host_dir}:/home/docker/.insight-config", docker_cmd)
        self.assertIn(f"{neat_config.cert_host_dir}:/sdk-cert", docker_cmd)

    def test_start_neat_container_mounts_builder_socket_when_opted_in(self):
        with TemporaryDirectory() as tmpdir:
            neat_config = NeatRunConfig(
                port_map={"schema": "sima.neat.port-map.v1"},
                port_args=[],
                config_host_dir=f"{tmpdir}/insight-config",
                cert_host_dir=f"{tmpdir}/sdk-cert",
                port_map_host_path=f"{tmpdir}/insight-config/port-map.json",
                cert_file_host_path=f"{tmpdir}/sdk-cert/neat-sdk.pem",
                key_file_host_path=f"{tmpdir}/sdk-cert/neat-sdk-key.pem",
                webrtc_host_ip="127.0.0.1",
                code_ui_token="token",
            )
            docker_result = Mock(returncode=0, stdout="container-id\n", stderr="")
            with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="aarch64"), \
                 patch("sima_cli.sdk.utils.os.makedirs"), \
                 patch("sima_cli.sdk.utils.configure_container"), \
                 patch("sima_cli.sdk.utils.configure_container_docker_builder") as configure_builder, \
                 patch("sima_cli.sdk.utils.resolve_container_build_socket_source", return_value="/run/user/1000/docker.sock"), \
                 patch("sima_cli.sdk.utils.resolve_container_build_socket_gid", return_value=991), \
                 patch("sima_cli.sdk.utils.detect_current_user", return_value=("devuser", 1000, 1000)), \
                 patch("sima_cli.sdk.neat.prepare_neat_container_run", return_value=neat_config), \
                 patch("sima_cli.sdk.neat.print_neat_setup_summary"), \
                 patch("sima_cli.sdk.network_doctor.validate_running_neat_container_network"), \
                 patch("sima_cli.sdk.utils.bootstrap_devkit_container"), \
                 patch("sima_cli.sdk.utils.subprocess.run", return_value=docker_result) as run:
                start_docker_container(
                    uid=1000,
                    gid=1000,
                    port=0,
                    workspace=tmpdir,
                    image="ghcr.io/sima-neat/sdk:latest",
                    container_build=True,
                    devkit_env={
                        "devkit_ip": "10.42.0.2",
                        "host_ip": "10.42.0.1",
                        "container_registry_sdk_address": "localhost:5000",
                        "container_registry_devkit_address": "10.42.0.1:5000",
                    },
                )

        docker_cmd = _last_docker_run_command(run)
        self.assertIn("/run/user/1000/docker.sock:/var/run/docker.sock", docker_cmd)
        self.assertIn("--group-add", docker_cmd)
        self.assertEqual(docker_cmd[docker_cmd.index("--group-add") + 1], "991")
        self.assertIn("DOCKER_HOST=unix:///var/run/docker.sock", docker_cmd)
        self.assertIn("SIMA_SDK_CONTAINER_BUILD=1", docker_cmd)
        self.assertIn("SIMA_CONTAINER_REGISTRY=localhost:5000", docker_cmd)
        self.assertIn("SIMA_DEVKIT_CONTAINER_REGISTRY=10.42.0.1:5000", docker_cmd)
        configure_builder.assert_called_once_with("ghcr.io-sima-neat-sdk-latest", "devuser")

    def test_start_ros2_container_only_maps_workspace_and_configures_user(self):
        with TemporaryDirectory() as tmpdir, \
             patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
             patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
             patch("sima_cli.sdk.utils.detect_current_user", return_value=("devuser", 1000, 1000)), \
             patch("sima_cli.sdk.utils.configure_container") as configure, \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            start_docker_container(
                uid=1000,
                gid=1000,
                port=0,
                workspace=tmpdir,
                image="ghcr.io/sima-vertical-solutions/ros2-sdk:humble",
                devkit_env={"devkit_ip": "10.77.77.121"},
                sdk_extensions_dir="/tmp/extensions",
            )

        docker_cmd = run_command.call_args_list[0].args[0]
        self.assertNotIn("--user=1000:1000", docker_cmd)
        self.assertIn(f"{tmpdir}:/workspace", docker_cmd)
        self.assertNotIn(f"{tmpdir}:/home/docker/sima-cli/", docker_cmd)
        self.assertIn('devcontainer.metadata=[{"remoteUser":"devuser","workspaceFolder":"/workspace"}]', docker_cmd)
        self.assertFalse(any("OPENVSCODE_" in arg for arg in docker_cmd))
        self.assertNotIn("SIMA_DEVKIT_IP=10.77.77.121", docker_cmd)
        self.assertNotIn("/tmp/extensions:/sdk-extensions", docker_cmd)
        configure.assert_called_once()
        self.assertTrue(configure.call_args.kwargs["user_and_workspace_only"])

    def test_start_neat_container_passes_no_insight_to_prepare(self):
        with TemporaryDirectory() as tmpdir, patch("sima_cli.sdk.utils._image_has_code_server", return_value=True):
            neat_config = NeatRunConfig(
                port_map={
                    "schema": "sima.neat.port-map.v1",
                    "cert": {"mount": "/sdk-cert", "certFile": "/sdk-cert/neat-sdk.pem", "keyFile": "/sdk-cert/neat-sdk-key.pem"},
                },
                port_args=[],
                config_host_dir=f"{tmpdir}/.sdk-latest/insight-config",
                cert_host_dir=f"{tmpdir}/.sdk-latest/sdk-cert",
                port_map_host_path=f"{tmpdir}/.sdk-latest/insight-config/neat-port-map.json",
                cert_file_host_path=f"{tmpdir}/.sdk-latest/sdk-cert/neat-sdk.pem",
                key_file_host_path=f"{tmpdir}/.sdk-latest/sdk-cert/neat-sdk-key.pem",
                webrtc_host_ip="",
            )
            docker_result = Mock(returncode=0, stdout="container-id\n", stderr="")
            with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.utils.os.makedirs"), \
                 patch("sima_cli.sdk.utils.configure_container"), \
                 patch("sima_cli.sdk.utils.detect_current_user", return_value=("devuser", 1000, 1000)), \
                 patch("sima_cli.sdk.neat.prepare_neat_container_run", return_value=neat_config) as prepare, \
                 patch("sima_cli.sdk.neat.print_neat_setup_summary"), \
                 patch("sima_cli.sdk.utils.subprocess.run", return_value=docker_result) as run:
                start_docker_container(
                    uid=1000,
                    gid=1000,
                    port=0,
                    workspace=tmpdir,
                    image="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest",
                    no_insight=True,
                    code_server_without_password=True,
                )

        self.assertTrue(prepare.call_args.kwargs["no_insight"])
        docker_cmd = _last_docker_run_command(run)
        self.assertNotIn("8022:8022/tcp", docker_cmd)
        self.assertNotIn("8554:8554/tcp", docker_cmd)
        self.assertNotIn("9900:9900/tcp", docker_cmd)
        self.assertNotIn("9999:9999/tcp", docker_cmd)
        self.assertNotIn("8081:8081/tcp", docker_cmd)
        self.assertNotIn("9000-9079:9000-9079/udp", docker_cmd)
        self.assertNotIn("9100-9179:9100-9179/udp", docker_cmd)
        self.assertNotIn("40000-40199:40000-40199/udp", docker_cmd)

        self.assertTrue(prepare.call_args.kwargs["code_server_without_password"])

    def test_passwordless_ignored_without_code_server(self):
        with TemporaryDirectory() as tmpdir, patch("sima_cli.sdk.utils._image_has_code_server", return_value=False):
            neat_config = NeatRunConfig(
                port_map={
                    "schema": "sima.neat.port-map.v1",
                    "cert": {"mount": "/sdk-cert", "certFile": "/sdk-cert/neat-sdk.pem", "keyFile": "/sdk-cert/neat-sdk-key.pem"},
                },
                port_args=[],
                config_host_dir=f"{tmpdir}/.sdk-latest/insight-config",
                cert_host_dir=f"{tmpdir}/.sdk-latest/sdk-cert",
                port_map_host_path=f"{tmpdir}/.sdk-latest/insight-config/neat-port-map.json",
                cert_file_host_path=f"{tmpdir}/.sdk-latest/sdk-cert/neat-sdk.pem",
                key_file_host_path=f"{tmpdir}/.sdk-latest/sdk-cert/neat-sdk-key.pem",
                webrtc_host_ip="",
            )
            docker_result = Mock(returncode=0, stdout="container-id\n", stderr="")
            with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.utils.os.makedirs"), \
                 patch("sima_cli.sdk.utils.configure_container"), \
                 patch("sima_cli.sdk.utils.detect_current_user", return_value=("devuser", 1000, 1000)), \
                 patch("sima_cli.sdk.neat.prepare_neat_container_run", return_value=neat_config) as prepare, \
                 patch("sima_cli.sdk.neat.print_neat_setup_summary"), \
                 patch("sima_cli.sdk.utils.subprocess.run", return_value=docker_result) as run:
                start_docker_container(
                    uid=1000,
                    gid=1000,
                    port=0,
                    workspace=tmpdir,
                    image="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest",
                    no_insight=True,
                    code_server_without_password=True,
                )

        self.assertTrue(prepare.call_args.kwargs["no_insight"])
        docker_cmd = _last_docker_run_command(run)
        self.assertNotIn("8022:8022/tcp", docker_cmd)
        self.assertNotIn("8554:8554/tcp", docker_cmd)
        self.assertNotIn("9900:9900/tcp", docker_cmd)
        self.assertNotIn("9999:9999/tcp", docker_cmd)
        self.assertNotIn("8081:8081/tcp", docker_cmd)
        self.assertNotIn("9000-9079:9000-9079/udp", docker_cmd)
        self.assertNotIn("9100-9179:9100-9179/udp", docker_cmd)
        self.assertNotIn("40000-40199:40000-40199/udp", docker_cmd)

        self.assertFalse(prepare.call_args.kwargs["code_server_without_password"])

    def test_start_neat_container_minimal_passes_no_insight_to_prepare_and_configure(self):
        with TemporaryDirectory() as tmpdir:
            neat_config = NeatRunConfig(
                port_map={"schema": "sima.neat.port-map.v1"},
                port_args=[],
                config_host_dir="",
                cert_host_dir="",
                port_map_host_path="",
                cert_file_host_path="",
                key_file_host_path="",
                webrtc_host_ip="",
            )
            docker_result = Mock(returncode=0, stdout="container-id\n", stderr="")
            with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.utils.configure_container") as configure, \
                 patch("sima_cli.sdk.utils.detect_current_user", return_value=("devuser", 1000, 1000)), \
                 patch("sima_cli.sdk.neat.prepare_neat_container_run", return_value=neat_config) as prepare, \
                 patch("sima_cli.sdk.neat.print_neat_setup_summary"), \
                 patch("sima_cli.sdk.utils.subprocess.run", return_value=docker_result) as run:
                start_docker_container(
                    uid=1000,
                    gid=1000,
                    port=0,
                    workspace=tmpdir,
                    image="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest",
                    minimal=True,
                )

        self.assertTrue(prepare.call_args.kwargs["no_insight"])
        self.assertTrue(configure.call_args.kwargs["minimal"])
        docker_cmd = _last_docker_run_command(run)
        self.assertNotIn("/home/docker/.insight-config", docker_cmd)
        self.assertNotIn("/sdk-cert", docker_cmd)

    def test_start_neat_container_minimal_does_not_create_insight_certificates(self):
        with TemporaryDirectory() as tmpdir:
            docker_result = Mock(returncode=0, stdout="container-id\n", stderr="")
            with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.utils.configure_container"), \
                 patch("sima_cli.sdk.utils.detect_current_user", return_value=("devuser", 1000, 1000)), \
                 patch("sima_cli.sdk.neat._ensure_certificates") as certs, \
                 patch("sima_cli.sdk.neat._detect_webrtc_host_ip") as webrtc, \
                 patch("sima_cli.sdk.utils.subprocess.run", return_value=docker_result) as run:
                start_docker_container(
                    uid=1000,
                    gid=1000,
                    port=0,
                    workspace=tmpdir,
                    image="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest",
                    minimal=True,
                )

        certs.assert_not_called()
        webrtc.assert_not_called()
        docker_cmd = run.call_args[0][0]
        self.assertNotIn("/home/docker/.insight-config", docker_cmd)
        self.assertNotIn("/sdk-cert", docker_cmd)
        self.assertNotIn("CONTAINER_HOST_IP=", docker_cmd)

    def test_setup_no_model_sdk_still_provisions_extension_mount(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk") as ensure_colima, \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value="/home/u/sima-sdk-extensions") as setup_extensions, \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container:
            setup_and_start(no_model_sdk=True, yes_to_all=True, noninteractive=True)

        self.assertFalse(setup_extensions.call_args.kwargs["for_model_compiler"])
        ensure_colima.assert_called_once_with(
            yes_to_all=True,
            noninteractive=True,
            require_udp=True,
        )
        self.assertEqual(
            start_container.call_args.kwargs["sdk_extensions_dir"],
            "/home/u/sima-sdk-extensions",
        )
        self.assertTrue(start_container.call_args.kwargs["no_model_sdk"])

    def _run_setup_for_studio(self, **kwargs):
        """Drive setup_and_start over one Neat image and return the start_docker_container mock."""
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk") as ensure_colima, \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value="/home/u/sima-sdk-extensions"), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
             patch("sima_cli.sdk.install.validate_cloudex_tun_device"), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container:
            setup_and_start(**kwargs)
        self._ensure_colima = ensure_colima
        return start_container

    def test_setup_forwards_all_extensions_to_new_container(self):
        start_container = self._run_setup_for_studio(noninteractive=True, all_extensions=True)
        self.assertTrue(start_container.call_args.kwargs["all_extensions"])

    def test_setup_installs_and_publishes_edgematic_studio_when_requested(self):
        start_container = self._run_setup_for_studio(
            edgematic_studio=True, yes_to_all=True, noninteractive=True
        )

        self.assertTrue(start_container.call_args.kwargs["install_edgematic_studio"])
        self.assertTrue(start_container.call_args.kwargs["publish_edgematic_studio_port"])
        self.assertFalse(start_container.call_args.kwargs["no_model_sdk"])

    def test_setup_publishes_edgematic_studio_port_without_installing(self):
        start_container = self._run_setup_for_studio(
            edgematic_studio_port=True, yes_to_all=True, noninteractive=True
        )

        self.assertFalse(start_container.call_args.kwargs["install_edgematic_studio"])
        self.assertTrue(start_container.call_args.kwargs["publish_edgematic_studio_port"])

    def test_setup_yes_does_not_enable_edgematic_studio(self):
        for noninteractive in (False, True):
            with self.subTest(noninteractive=noninteractive), \
                 patch("sima_cli.sdk.utils.yes_no_prompt") as prompt:
                start_container = self._run_setup_for_studio(
                    yes_to_all=True, noninteractive=noninteractive
                )
            prompt.assert_not_called()
            self.assertFalse(start_container.call_args.kwargs.get("prompt_edgematic_studio", False))
            self.assertTrue(start_container.call_args.kwargs["yes_to_all"])
            self.assertFalse(start_container.call_args.kwargs["publish_edgematic_studio_port"])

    def test_setup_skips_edgematic_studio_without_yes_in_noninteractive_mode(self):
        start_container = self._run_setup_for_studio(noninteractive=True)
        self.assertFalse(start_container.call_args.kwargs["install_edgematic_studio"])
        self.assertFalse(start_container.call_args.kwargs["publish_edgematic_studio_port"])

    def test_setup_interactive_default_skips_studio_and_its_port(self):
        with patch("sima_cli.sdk.utils.yes_no_prompt") as prompt:
            start_container = self._run_setup_for_studio()

        prompt.assert_not_called()
        self.assertFalse(start_container.call_args.kwargs["install_edgematic_studio"])
        self.assertFalse(start_container.call_args.kwargs.get("prompt_edgematic_studio", False))
        self.assertFalse(start_container.call_args.kwargs["publish_edgematic_studio_port"])

    def test_legacy_studio_prompt_does_not_opt_in_even_with_yes(self):
        for yes_to_all in (False, True):
            with self.subTest(yes_to_all=yes_to_all), \
                 patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
                 patch("sima_cli.sdk.utils.run_command"), \
                 patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
                 patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
                 patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed"), \
                 patch("sima_cli.sdk.utils._sync_codex_skills"), \
                 patch("sima_cli.sdk.utils.install_neat_playbooks"), \
                 patch("sima_cli.sdk.utils.ensure_codex_vscode_extension_installed"), \
                 patch("sima_cli.sdk.utils.yes_no_prompt") as prompt, \
                 patch("sima_cli.sdk.utils.ensure_edgematic_studio_installed") as studio:
                from sima_cli.sdk.utils import configure_container

                installed = configure_container(
                    "container", prompt_edgematic_studio=True, yes_to_all=yes_to_all
                )

            prompt.assert_not_called()
            studio.assert_not_called()
            self.assertFalse(installed)

    def test_edgematic_studio_choice_defaults_to_off_without_a_terminal(self):
        with patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
             patch("sima_cli.sdk.utils.yes_no_prompt") as prompt:
            self.assertEqual(
                resolve_edgematic_studio_choice(interactive=False),
                (False, False),
            )

        prompt.assert_not_called()

    def test_edgematic_studio_choice_requires_explicit_opt_in(self):
        for interactive in (False, True):
            for auto_install in (False, True):
                with self.subTest(interactive=interactive, auto_install=auto_install), \
                     patch("sima_cli.sdk.utils.yes_no_prompt") as prompt, \
                     patch("sima_cli.sdk.utils.console.print") as display, \
                     patch("builtins.print") as printed:
                    self.assertEqual(
                        resolve_edgematic_studio_choice(
                            interactive=interactive, auto_install=auto_install
                        ),
                        (False, False),
                    )
                prompt.assert_not_called()
                display.assert_not_called()
                printed.assert_not_called()


    def test_setup_unsupported_studio_architecture_skips_prompt_and_port(self):
        with patch("sima_cli.sdk.install._edgematic_studio_arch", return_value=""):
            start_container = self._run_setup_for_studio(yes_to_all=True)
        self.assertFalse(start_container.call_args.kwargs.get("prompt_edgematic_studio", False))
        self.assertFalse(start_container.call_args.kwargs["install_edgematic_studio"])
        self.assertFalse(start_container.call_args.kwargs["publish_edgematic_studio_port"])

    def test_setup_no_edgematic_studio_skips_install_and_port(self):
        # An explicit no binds nothing on the host.
        start_container = self._run_setup_for_studio(
            no_edgematic_studio=True, yes_to_all=True, noninteractive=True
        )

        self.assertFalse(start_container.call_args.kwargs["install_edgematic_studio"])
        self.assertFalse(start_container.call_args.kwargs["publish_edgematic_studio_port"])

    def test_setup_no_insight_skips_edgematic_studio_without_prompting(self):
        with patch("sima_cli.sdk.utils.yes_no_prompt") as prompt:
            start_container = self._run_setup_for_studio(no_insight=True)

        prompt.assert_not_called()
        self._ensure_colima.assert_called_once_with(
            yes_to_all=False,
            noninteractive=False,
            require_udp=False,
        )
        self.assertFalse(start_container.call_args.kwargs["install_edgematic_studio"])
        self.assertFalse(start_container.call_args.kwargs["publish_edgematic_studio_port"])

    def test_setup_minimal_skips_edgematic_studio(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container:
            setup_and_start(minimal=True, yes_to_all=True, noninteractive=True)

        self.assertFalse(start_container.call_args.kwargs["install_edgematic_studio"])
        self.assertFalse(start_container.call_args.kwargs["publish_edgematic_studio_port"])

    def test_setup_rejects_edgematic_studio_with_no_insight(self):
        # Silently dropping an explicit positive option would be worse than failing.
        for kwargs, expected in (
            ({"edgematic_studio": True, "no_insight": True}, "--edgematic-studio"),
            ({"edgematic_studio_port": True, "minimal": True}, "--edgematic-studio-port"),
        ):
            with self.subTest(**kwargs):
                with self.assertRaises(RuntimeError) as raised:
                    setup_and_start(yes_to_all=True, noninteractive=True, **kwargs)

                self.assertIn(expected, str(raised.exception))

    def test_setup_warns_that_edgematic_studio_options_cannot_reach_an_existing_container(self):
        for option, kwargs in (
            ("--edgematic-studio", {"edgematic_studio": True}),
            ("--edgematic-studio-port", {"edgematic_studio_port": True}),
            # Without the warning the opt-out would be dropped silently and keep Studio's port.
            ("--no-edgematic-studio", {"no_edgematic_studio": True}),
        ):
            with self.subTest(option=option):
                output = self._run_setup_on_an_existing_studio_container(**kwargs)
                self.assertIn(f"{option} has no effect on the existing container", output)

    def _run_setup_on_an_existing_studio_container(self, **kwargs):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.neat.refresh_neat_certificates"), \
             patch("sima_cli.sdk.install.ensure_codex_vscode_extension_installed"), \
             patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value="/tmp/extensions"), \
             patch("sima_cli.sdk.install._link_agent_sessions"), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value="sdk-latest"), \
             patch("sima_cli.sdk.install.is_container_running", return_value=True), \
             patch("sima_cli.sdk.install.check_os", return_value="linux"), \
             patch("sima_cli.sdk.install.detect_current_user", return_value=("devuser", 1000, 1000)), \
             patch("sima_cli.sdk.install.configure_container_user"), \
             patch("sima_cli.sdk.install._refresh_mpk_config_json"), \
             patch("sima_cli.sdk.install.subprocess.run", return_value=Mock(returncode=0)), \
             patch("sima_cli.sdk.install.click.echo") as echoed:
            setup_and_start(yes_to_all=True, noninteractive=True, **kwargs)

        return "\n".join(str(call.args[0]) for call in echoed.call_args_list if call.args)

    def test_setup_warns_for_larger_insight_channel_count_and_forwards_it(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        fake_console = Mock()
        with patch("sima_cli.sdk.install.Console", return_value=fake_console), \
             patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value="/tmp/extensions"), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container:
            setup_and_start(
                insight_video_channels=12,
                yes_to_all=True,
                noninteractive=True,
            )

        warning_panels = [
            call.args[0]
            for call in fake_console.print.call_args_list
            if getattr(call.args[0], "title", "") == "⚠️  Increased Port-Collision Risk"
        ]
        self.assertEqual(len(warning_panels), 1)
        self.assertIn("48 channel ports", str(warning_panels[0].renderable))
        self.assertEqual(start_container.call_args.kwargs["insight_video_channels"], 12)

    def test_setup_passes_yes_to_all_to_colima_devkit_network_warning(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.warn_if_colima_devkit_network_may_need_bridged") as warn_colima, \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions") as setup_extensions, \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container"):
            setup_and_start(
                no_model_sdk=True,
                yes_to_all=True,
                noninteractive=False,
                devkit_ip="10.0.0.244",
            )

        setup_extensions.assert_called_once()
        warn_colima.assert_called_once_with(
            "10.0.0.244",
            noninteractive=False,
            yes_to_all=True,
            require_udp=True,
        )

    def test_setup_minimal_skips_extension_directory_and_passes_flags(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk") as ensure_colima, \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions") as setup_extensions, \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container:
            setup_and_start(minimal=True, yes_to_all=True, noninteractive=True)

        setup_extensions.assert_not_called()
        ensure_colima.assert_called_once_with(
            yes_to_all=True,
            noninteractive=True,
            require_udp=False,
        )
        self.assertEqual(start_container.call_args.kwargs["sdk_extensions_dir"], "")
        self.assertTrue(start_container.call_args.kwargs["no_model_sdk"])
        self.assertTrue(start_container.call_args.kwargs["minimal"])
        self.assertTrue(start_container.call_args.kwargs["no_insight"])

    def test_setup_forwards_passwordless_to_container_creation(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions") as setup_extensions, \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container:
            setup_and_start(code_server_without_password=True, minimal=True, yes_to_all=True, noninteractive=True)

        setup_extensions.assert_not_called()
        self.assertEqual(start_container.call_args.kwargs["sdk_extensions_dir"], "")
        self.assertTrue(start_container.call_args.kwargs["no_model_sdk"])
        self.assertTrue(start_container.call_args.kwargs["minimal"])
        self.assertTrue(start_container.call_args.kwargs["no_insight"])

        self.assertTrue(start_container.call_args.kwargs["code_server_without_password"])

    def test_filter_images_by_selector_matches_ref_tag_and_substring(self):
        from sima_cli.sdk.utils import filter_images_by_selector
        images = ["ghcr.io/sima-neat/sdk:latest", "ghcr.io/sima-neat/sdk:v2.1.2"]
        self.assertEqual(
            filter_images_by_selector(images, ("ghcr.io/sima-neat/sdk:latest",)),
            ["ghcr.io/sima-neat/sdk:latest"],
        )
        self.assertEqual(
            filter_images_by_selector(images, ("v2.1.2",)),
            ["ghcr.io/sima-neat/sdk:v2.1.2"],
        )
        self.assertEqual(
            filter_images_by_selector(images, ("latest",)),
            ["ghcr.io/sima-neat/sdk:latest"],
        )

    def test_filter_images_by_selector_exits_on_no_match(self):
        from sima_cli.sdk.utils import filter_images_by_selector
        with self.assertRaises(SystemExit):
            filter_images_by_selector(["ghcr.io/sima-neat/sdk:latest"], ("nope",))

    def test_setup_image_selector_bypasses_prompt_and_starts_only_that_image(self):
        images = ["ghcr.io/sima-neat/sdk:latest", "ghcr.io/sima-neat/sdk:v2.1.2"]
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=images), \
             patch("sima_cli.sdk.install.prompt_image_selection") as prompt, \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value="/tmp/ext"), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container:
            setup_and_start(
                no_model_sdk=True,
                yes_to_all=True,
                noninteractive=True,
                image_selectors=("ghcr.io/sima-neat/sdk:latest",),
            )

        prompt.assert_not_called()
        start_container.assert_called_once()
        self.assertEqual(start_container.call_args.kwargs["image"], "ghcr.io/sima-neat/sdk:latest")

    def test_sdk_setup_image_option_is_forwarded(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(sdk, ["setup", "--image", "ghcr.io/sima-neat/sdk:latest", "-y", "-n"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(
            setup_start.call_args.kwargs["image_selectors"],
            ("ghcr.io/sima-neat/sdk:latest",),
        )

    def test_sdk_setup_forwards_container_registry_choices(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"), \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(
                sdk,
                [
                    "setup",
                    "--devkit",
                    "10.42.0.2",
                    "--container-registry-port",
                    "5050",
                    "-y",
                    "-n",
                ],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(setup_start.call_args.kwargs["container_registry_port"], 5050)
        self.assertFalse(setup_start.call_args.kwargs["no_container_registry"])

    def test_sdk_setup_rejects_registry_port_when_registry_is_skipped(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker"):
            result = runner.invoke(
                sdk,
                [
                    "setup",
                    "--no-container-registry",
                    "--container-registry-port",
                    "5050",
                ],
            )

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("cannot be used", result.output)

    def test_sdk_setup_does_not_expose_container_build_option(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker") as docker_preflight:
            result = runner.invoke(sdk, ["setup", "--help"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("--container-build", result.output)
        docker_preflight.assert_not_called()

    def test_sdk_setup_runs_docker_preflight_for_action(self):
        runner = CliRunner()
        with patch("sima_cli.sdk.commands.check_and_start_docker") as docker_preflight, \
             patch("sima_cli.sdk.commands.setup_and_start") as setup_start:
            result = runner.invoke(sdk, ["setup", "-y", "-n"])

        self.assertEqual(result.exit_code, 0, result.output)
        docker_preflight.assert_called_once_with()
        setup_start.assert_called_once()

    def test_setup_automatically_enables_container_build_for_sdk_3(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.sdk_image_uses_automatic_container_build", return_value=True), \
             patch("sima_cli.sdk.install.validate_host_container_build_toolchain") as preflight, \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value="/tmp/ext"), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container:
            setup_and_start(
                no_model_sdk=True,
                yes_to_all=True,
                noninteractive=True,
            )

        preflight.assert_called_once_with()
        self.assertTrue(start_container.call_args.kwargs["container_build"])

    def test_setup_automatically_sets_up_registry_for_sdk_3_with_devkit(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        devkit_env = {
            "devkit_ip": "10.42.0.2",
            "host_ip": "10.42.0.1",
            "workspace": "/tmp/workspace",
        }
        registry_env = {
            **devkit_env,
            "container_registry_sdk_address": "localhost:5000",
            "container_registry_devkit_address": "10.42.0.1:5000",
        }
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.warn_if_colima_devkit_network_may_need_bridged"), \
             patch("sima_cli.sdk.install.sdk_image_uses_automatic_container_build", return_value=True), \
             patch("sima_cli.sdk.install.validate_host_container_build_toolchain"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=devkit_env), \
             patch("sima_cli.sdk.install._setup_devkit_container_registry", return_value=registry_env) as setup_registry, \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value="/tmp/ext"), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container:
            setup_and_start(
                devkit_ip="10.42.0.2",
                no_model_sdk=True,
                yes_to_all=True,
                noninteractive=True,
            )

        setup_registry.assert_called_once_with(
            devkit_env,
            no_container_registry=False,
            container_registry_port=None,
            noninteractive=True,
            yes_to_all=True,
        )
        self.assertEqual(start_container.call_args.kwargs["devkit_env"], registry_env)

    def test_setup_warns_for_snap_docker_with_neat_sdk(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.is_snap_docker_cli", return_value=True), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions") as setup_extensions, \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=None), \
             patch("sima_cli.sdk.install.start_docker_container") as start_container, \
             patch("sima_cli.sdk.install.Console.print") as console_print:
            setup_and_start(no_model_sdk=True, yes_to_all=True, noninteractive=True)

        setup_extensions.assert_called_once()
        start_container.assert_called_once()
        snap_panels = [
            call.args[0]
            for call in console_print.call_args_list
            if "Snap Docker" in str(getattr(call.args[0], "title", ""))
        ]
        self.assertEqual(1, len(snap_panels))
        self.assertIn("Snap Docker detected", str(snap_panels[0].renderable))

    def test_snap_docker_detection_checks_resolved_snap_shim(self):
        with patch("sima_cli.sdk.utils.shutil.which", return_value="/usr/bin/docker"), \
             patch("sima_cli.sdk.utils.os.path.realpath", return_value="/snap/bin/docker"):
            self.assertTrue(is_snap_docker_cli())

    def test_refresh_mpk_config_skips_neat_sdk_selection(self):
        with patch("sima_cli.sdk.install.get_all_containers", side_effect=AssertionError("should not inspect containers")):
            _refresh_mpk_config_json(["ghcr.io/sima-neat/sdk:latest"])

    def test_setup_no_insight_refuses_existing_neat_container(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value=None), \
             patch("sima_cli.sdk.install._link_agent_sessions"), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value="ghcr.io-sima-neat-sdk-latest"):
            with self.assertRaisesRegex(RuntimeError, "Cannot apply --no-insight"):
                setup_and_start(no_insight=True, yes_to_all=False, noninteractive=False)

    def test_setup_passwordless_refuses_existing_neat_container(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        with patch("sima_cli.sdk.utils._existing_container_has_code_server", return_value=True) as detect, \
             patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value=None), \
             patch("sima_cli.sdk.install._link_agent_sessions"), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value="ghcr.io-sima-neat-sdk-latest"):
            with self.assertRaisesRegex(RuntimeError, "Cannot apply --code-server-without-password"):
                setup_and_start(code_server_without_password=True, yes_to_all=False, noninteractive=False)

        detect.assert_called_once_with("ghcr.io-sima-neat-sdk-latest")

    def test_setup_repairs_existing_container_user_mapping_before_attach(self):
        image = "ghcr.io/sima-neat/sdk:latest"
        container = "ghcr.io-sima-neat-sdk-latest"
        with patch("sima_cli.sdk.neat.refresh_neat_certificates") as refresh_certs, \
             patch("sima_cli.sdk.install.ensure_codex_vscode_extension_installed"), \
             patch("sima_cli.sdk.install.ensure_simasdkbridge_network"), \
             patch("sima_cli.sdk.install.syscheck"), \
             patch("sima_cli.sdk.install.get_local_sima_images", return_value=[image]), \
             patch("sima_cli.sdk.install.prompt_image_selection", return_value=[image]), \
             patch("sima_cli.sdk.install.ensure_colima_resources_for_neat_sdk"), \
             patch("sima_cli.sdk.install.get_container_status", return_value={container: "running"}), \
             patch("sima_cli.sdk.install.get_workspace", return_value="/tmp/workspace"), \
             patch("sima_cli.sdk.install._setup_devkit_share", return_value=None), \
             patch("sima_cli.sdk.install._setup_sdk_extensions", return_value="/tmp/ext"), \
             patch("sima_cli.sdk.install.confirm_to_remove_exiting_container", return_value=container), \
             patch("sima_cli.sdk.install.is_container_running", return_value=True), \
             patch("sima_cli.sdk.install.check_os", return_value="linux"), \
             patch("sima_cli.sdk.install.detect_current_user", return_value=("devuser", 1000, 1000)), \
             patch("sima_cli.sdk.install.configure_container_user") as configure_user, \
             patch("sima_cli.sdk.install._refresh_mpk_config_json"), \
             patch("sima_cli.sdk.install.subprocess.run", return_value=Mock(returncode=0)) as run:
            setup_and_start(no_model_sdk=True, yes_to_all=True, noninteractive=True)

        refresh_certs.assert_called_once_with(
            "/tmp/workspace", container, None, yes_to_all=True, noninteractive=True,
        )
        configure_user.assert_called_once_with(container, "devuser", 1000, 1000)
        self.assertEqual(
            run.call_args.args[0],
            ["docker", "exec", "-it", "-u", "devuser", container, "bash", "-l"],
        )

    def test_start_neat_container_uses_valid_short_hostname_for_long_image_tag(self):
        with TemporaryDirectory() as tmpdir:
            image = "ghcr.io/sima-neat/sdk-feature-devkit-sync:76b8a6bad7e0c3e0b98c356c1879b98d32a90782"
            container_name = sanitize_container_name(image)
            hostname = sanitize_container_hostname(container_name)
            neat_config = NeatRunConfig(
                port_map={
                    "schema": "sima.neat.port-map.v1",
                    "mainUI": {"protocol": "tcp", "host": 9900, "container": 9900},
                    "codeUI": {"protocol": "tcp", "host": 9999, "container": 9999},
                    "videoUI": {"protocol": "tcp", "host": 8081, "container": 8081},
                    "webSSH": {"protocol": "tcp", "host": 8022, "container": 8022},
                    "rtsp": {"tcp": {"host": 8554, "container": 8554}},
                    "videoUDP": {"protocol": "udp", "containerStart": 9000, "containerEnd": 9079, "hostStart": 9000, "hostEnd": 9079},
                    "metadataUDP": {"protocol": "udp", "containerStart": 9100, "containerEnd": 9179, "hostStart": 9100, "hostEnd": 9179},
                    "webRTC": {"protocol": "udp", "containerStart": 40000, "containerEnd": 40199, "hostStart": 40000, "hostEnd": 40199},
                    "cert": {"mount": "/sdk-cert", "certFile": "/sdk-cert/neat-sdk.pem", "keyFile": "/sdk-cert/neat-sdk-key.pem"},
                },
                port_args=[],
                config_host_dir=f"{tmpdir}/.{container_name}/insight-config",
                cert_host_dir=f"{tmpdir}/.{container_name}/sdk-cert",
                port_map_host_path=f"{tmpdir}/.{container_name}/insight-config/neat-port-map.json",
                cert_file_host_path=f"{tmpdir}/.{container_name}/sdk-cert/neat-sdk.pem",
                key_file_host_path=f"{tmpdir}/.{container_name}/sdk-cert/neat-sdk-key.pem",
                webrtc_host_ip="10.0.0.76",
            )
            docker_result = Mock(returncode=0, stdout="container-id\n", stderr="")
            with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.utils.os.makedirs"), \
                 patch("sima_cli.sdk.utils.configure_container"), \
                 patch("sima_cli.sdk.utils.detect_current_user", return_value=("runner", 1001, 1001)), \
                 patch("sima_cli.sdk.neat.prepare_neat_container_run", return_value=neat_config), \
                 patch("sima_cli.sdk.neat.print_neat_setup_summary"), \
                 patch("sima_cli.sdk.utils.subprocess.run", return_value=docker_result) as run:
                start_docker_container(
                    uid=1001,
                    gid=1001,
                    port=0,
                    workspace=tmpdir,
                    image=image,
                )

        docker_cmd = _last_docker_run_command(run)
        hostname_index = docker_cmd.index("--hostname") + 1
        self.assertEqual(docker_cmd[hostname_index], hostname)
        self.assertLessEqual(len(docker_cmd[hostname_index]), 63)
        self.assertIn("--name", docker_cmd)
        self.assertIn(container_name, docker_cmd)

    def test_start_neat_container_retries_when_docker_reports_port_collision(self):
        with TemporaryDirectory() as tmpdir:
            first_config = NeatRunConfig({}, ["9900:9900/tcp"], f"{tmpdir}/config1", f"{tmpdir}/cert1", "", "", "")
            second_config = NeatRunConfig({}, ["19900:9900/tcp"], f"{tmpdir}/config2", f"{tmpdir}/cert2", "", "", "")
            failed = Mock(returncode=125, stdout="", stderr="port is already allocated")
            inspect_created = Mock(returncode=0, stdout="created\n", stderr="")
            removed = Mock(returncode=0, stdout="", stderr="")
            succeeded = Mock(returncode=0, stdout="container-id\n", stderr="")
            with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.utils.os.makedirs"), \
                 patch("sima_cli.sdk.utils.configure_container"), \
                 patch("sima_cli.sdk.neat.prepare_neat_container_run", side_effect=[first_config, second_config]) as prepare, \
                 patch("sima_cli.sdk.neat.print_neat_setup_summary"), \
                 patch("sima_cli.sdk.utils._container_code_ui_backend", return_value="openvscode"), \
                 patch("sima_cli.sdk.utils.subprocess.run", side_effect=[failed, inspect_created, removed, succeeded]) as run:
                start_docker_container(
                    uid=1000,
                    gid=1000,
                    port=0,
                    workspace=tmpdir,
                    image="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest",
                )

        self.assertEqual(prepare.call_count, 2)
        self.assertEqual(run.call_count, 4)
        self.assertEqual(run.call_args_list[1][0][0][:3], ["docker", "inspect", "-f"])
        self.assertEqual(run.call_args_list[2][0][0], ["docker", "rm", "-f", "ghcr.io-sima-neat-sdk-feature-devkit-sync-latest"])
        self.assertIn("19900:9900/tcp", _last_docker_run_command(run))

    def test_start_neat_container_excludes_failed_port_map_on_retry(self):
        with TemporaryDirectory() as tmpdir:
            first_config = NeatRunConfig(
                {
                    "schema": "sima.neat.port-map.v1",
                    "videoUDP": {
                        "protocol": "udp",
                        "containerStart": 9000,
                        "containerEnd": 9079,
                        "hostStart": 9000,
                        "hostEnd": 9079,
                    },
                },
                ["9000-9079:9000-9079/udp"],
                f"{tmpdir}/config1",
                f"{tmpdir}/cert1",
                "",
                "",
                "",
            )
            second_config = NeatRunConfig(
                {
                    "schema": "sima.neat.port-map.v1",
                    "videoUDP": {
                        "protocol": "udp",
                        "containerStart": 9000,
                        "containerEnd": 9079,
                        "hostStart": 18000,
                        "hostEnd": 18079,
                    },
                },
                ["18000-18079:9000-9079/udp"],
                f"{tmpdir}/config2",
                f"{tmpdir}/cert2",
                "",
                "",
                "",
            )
            prepare_reserved_args = []

            def prepare_side_effect(**kwargs):
                prepare_reserved_args.append(set(kwargs["reserved_ports"]))
                return first_config if len(prepare_reserved_args) == 1 else second_config

            failed = Mock(
                returncode=125,
                stdout="",
                stderr="Bind for 0.0.0.0:9000 failed: port is already allocated",
            )
            inspect_created = Mock(returncode=0, stdout="created\n", stderr="")
            removed = Mock(returncode=0, stdout="", stderr="")
            succeeded = Mock(returncode=0, stdout="container-id\n", stderr="")
            with patch("sima_cli.sdk.utils.platform.system", return_value="Linux"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.utils.os.makedirs"), \
                 patch("sima_cli.sdk.utils.configure_container"), \
                 patch("sima_cli.sdk.neat.prepare_neat_container_run", side_effect=prepare_side_effect), \
                 patch("sima_cli.sdk.neat.print_neat_setup_summary"), \
                 patch("sima_cli.sdk.utils._container_code_ui_backend", return_value="openvscode"), \
                 patch("sima_cli.sdk.utils.subprocess.run", side_effect=[failed, inspect_created, removed, succeeded]) as run:
                start_docker_container(
                    uid=1000,
                    gid=1000,
                    port=0,
                    workspace=tmpdir,
                    image="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest",
                )

        self.assertEqual(prepare_reserved_args[0], set())
        self.assertIn(("udp", 9000), prepare_reserved_args[1])
        self.assertIn(("udp", 9079), prepare_reserved_args[1])
        self.assertIn("18000-18079:9000-9079/udp", _last_docker_run_command(run))

    def test_non_neat_container_does_not_prepare_neat_config(self):
        with TemporaryDirectory() as tmpdir:
            with patch("sima_cli.sdk.neat.prepare_neat_container_run") as prepare, \
                 patch("sima_cli.sdk.utils.configure_container"), \
                 patch("sima_cli.sdk.utils.run_command") as run_command:
                start_docker_container(
                    uid=1000,
                    gid=1000,
                    port=0,
                    workspace=tmpdir,
                    image="elxr:latest",
                )

        prepare.assert_not_called()
        docker_cmd = run_command.call_args_list[0][0][0]
        self.assertIn("--user=1000:1000", docker_cmd)
        self.assertNotIn("/home/docker/.insight-config", docker_cmd)
        self.assertNotIn("/sdk-cert", docker_cmd)

    def test_extract_sdk_base_version(self):
        sdk_release = "\n".join([
            "SDK Version = 2.0.0_Palette_SDK_neat_main_780365a",
            "eLXr Version = 2.0.0_release_neat_main_780365a",
        ])

        self.assertEqual(_extract_sdk_base_version(sdk_release), "2.0.0")

    def test_copy_sima_cli_auth_cache_skips_non_neat_image(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="artifacts.eng.sima.ai/elxr:2.1.0"), \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            _copy_sima_cli_auth_cache_to_container("container", "devuser", 1000, 1000)

        run_command.assert_not_called()

    def test_copy_sima_cli_auth_cache_copies_existing_files_for_neat(self):
        with TemporaryDirectory() as tmpdir:
            auth_dir = Path(tmpdir) / ".sima-cli"
            auth_dir.mkdir()
            (auth_dir / ".tokens.json").write_text("{}", encoding="utf-8")
            (auth_dir / ".sima-cli-cookies.txt").write_text("# cookies", encoding="utf-8")

            with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
                 patch("sima_cli.sdk.utils.os.path.expanduser", return_value=str(auth_dir)), \
                 patch("sima_cli.sdk.utils.run_command") as run_command:
                _copy_sima_cli_auth_cache_to_container("container", "devuser", 1000, 1000)

        calls = run_command.call_args_list
        self.assertEqual(calls[:2], [
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "mkdir", "-p", "/home/devuser/.sima-cli",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "chown", "1000:1000", "/home/devuser/.sima-cli",
            ], fatal=False),
        ])
        self.assertEqual(len(calls), 8)
        self.assertEqual(calls[2], unittest.mock.call([
            "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.tokens.json",
        ], fatal=False))
        self.assertEqual(calls[3].args[0][0:2], ["docker", "cp"])
        self.assertTrue(Path(calls[3].args[0][2]).is_absolute())
        self.assertTrue(Path(calls[3].args[0][2]).name == ".tokens.json")
        self.assertEqual(calls[3].args[0][3], "container:/home/devuser/.sima-cli/.tokens.json")
        self.assertEqual(calls[4], unittest.mock.call([
            "docker", "exec", "-u", "root", "container", "chown", "1000:1000", "/home/devuser/.sima-cli/.tokens.json",
        ], fatal=False))
        self.assertEqual(calls[5], unittest.mock.call([
            "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.sima-cli-cookies.txt",
        ], fatal=False))
        self.assertEqual(calls[6].args[0][0:2], ["docker", "cp"])
        self.assertTrue(Path(calls[6].args[0][2]).is_absolute())
        self.assertTrue(Path(calls[6].args[0][2]).name == ".sima-cli-cookies.txt")
        self.assertEqual(calls[6].args[0][3], "container:/home/devuser/.sima-cli/.sima-cli-cookies.txt")
        self.assertEqual(calls[7], unittest.mock.call([
            "docker", "exec", "-u", "root", "container", "chown", "1000:1000", "/home/devuser/.sima-cli/.sima-cli-cookies.txt",
        ], fatal=False))

    def test_copy_sima_cli_auth_cache_cleans_partial_target_when_copy_fails(self):
        with TemporaryDirectory() as tmpdir:
            auth_dir = Path(tmpdir) / ".sima-cli"
            auth_dir.mkdir()
            (auth_dir / ".tokens.json").write_text("{}", encoding="utf-8")

            with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
                 patch("sima_cli.sdk.utils.os.path.expanduser", return_value=str(auth_dir)), \
                 patch("sima_cli.sdk.utils.run_command", side_effect=[True, True, True, False, True]) as run_command:
                _copy_sima_cli_auth_cache_to_container("container", "devuser", 1000, 1000)

        self.assertEqual(run_command.call_args_list, [
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "mkdir", "-p", "/home/devuser/.sima-cli",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "chown", "1000:1000", "/home/devuser/.sima-cli",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.tokens.json",
            ], fatal=False),
            unittest.mock.call([
                "docker", "cp", unittest.mock.ANY, "container:/home/devuser/.sima-cli/.tokens.json",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.tokens.json",
            ], fatal=False),
        ])

    def test_copy_sima_cli_auth_cache_continues_when_one_file_fails(self):
        with TemporaryDirectory() as tmpdir:
            auth_dir = Path(tmpdir) / ".sima-cli"
            auth_dir.mkdir()
            (auth_dir / ".tokens.json").write_text("{}", encoding="utf-8")
            (auth_dir / ".sima-cli-cookies.txt").write_text("# cookies", encoding="utf-8")

            with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
                 patch("sima_cli.sdk.utils.os.path.expanduser", return_value=str(auth_dir)), \
                 patch("sima_cli.sdk.utils.run_command", side_effect=[True, True, True, False, True, True, True, True]) as run_command:
                _copy_sima_cli_auth_cache_to_container("container", "devuser", 1000, 1000)

        self.assertEqual(run_command.call_args_list, [
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "mkdir", "-p", "/home/devuser/.sima-cli",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "chown", "1000:1000", "/home/devuser/.sima-cli",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.tokens.json",
            ], fatal=False),
            unittest.mock.call([
                "docker", "cp", unittest.mock.ANY, "container:/home/devuser/.sima-cli/.tokens.json",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.tokens.json",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.sima-cli-cookies.txt",
            ], fatal=False),
            unittest.mock.call([
                "docker", "cp", unittest.mock.ANY, "container:/home/devuser/.sima-cli/.sima-cli-cookies.txt",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "chown", "1000:1000", "/home/devuser/.sima-cli/.sima-cli-cookies.txt",
            ], fatal=False),
        ])

    def test_copy_sima_cli_auth_cache_leaves_directory_writable_when_all_files_fail(self):
        with TemporaryDirectory() as tmpdir:
            auth_dir = Path(tmpdir) / ".sima-cli"
            auth_dir.mkdir()
            (auth_dir / ".tokens.json").write_text("{}", encoding="utf-8")
            (auth_dir / ".sima-cli-cookies.txt").write_text("# cookies", encoding="utf-8")

            with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
                 patch("sima_cli.sdk.utils.os.path.expanduser", return_value=str(auth_dir)), \
                 patch("sima_cli.sdk.utils.run_command", side_effect=[True, True, True, False, True, True, False, True]) as run_command:
                _copy_sima_cli_auth_cache_to_container("container", "devuser", 1000, 1000)

        self.assertEqual(run_command.call_args_list, [
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "mkdir", "-p", "/home/devuser/.sima-cli",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "chown", "1000:1000", "/home/devuser/.sima-cli",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.tokens.json",
            ], fatal=False),
            unittest.mock.call([
                "docker", "cp", unittest.mock.ANY, "container:/home/devuser/.sima-cli/.tokens.json",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.tokens.json",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.sima-cli-cookies.txt",
            ], fatal=False),
            unittest.mock.call([
                "docker", "cp", unittest.mock.ANY, "container:/home/devuser/.sima-cli/.sima-cli-cookies.txt",
            ], fatal=False),
            unittest.mock.call([
                "docker", "exec", "-u", "root", "container", "rm", "-f", "/home/devuser/.sima-cli/.sima-cli-cookies.txt",
            ], fatal=False),
        ])

    def test_model_sdk_extension_skips_non_neat_elxr_image(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="artifacts.eng.sima.ai/elxr:2.1.0"), \
             patch("sima_cli.sdk.model_compiler.inquirer.select") as prompt, \
             patch("sima_cli.sdk.utils.subprocess.run") as run:
            ensure_model_sdk_extension_installed("container", "docker")

        prompt.assert_not_called()
        run.assert_not_called()

    def test_model_sdk_extension_rejects_arm64_before_2_1_1(self):
        sdk_release = "SDK Version = 2.0.0_Palette_SDK_neat_main_780365a\n"
        read_result = unittest.mock.Mock(returncode=0, stdout=sdk_release)

        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
             patch("sima_cli.sdk.utils.sys.stdin.isatty", return_value=True), \
             patch("sima_cli.sdk.model_compiler.inquirer.select") as prompt, \
             patch("sima_cli.sdk.utils.subprocess.run", side_effect=[read_result, unittest.mock.Mock(returncode=0, stdout="aarch64\n")]) as run, \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            with self.assertRaisesRegex(click.ClickException, "architecture arm64"):
                ensure_model_sdk_extension_installed("container", "docker")

        prompt.assert_not_called()
        self.assertEqual(run.call_count, 2)
        run_command.assert_not_called()

    def test_model_sdk_extension_skips_when_user_declines(self):
        sdk_release = "SDK Version = 2.0.0_Palette_SDK_neat_main_780365a\n"
        read_result = unittest.mock.Mock(returncode=0, stdout=sdk_release)

        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
             patch("sima_cli.sdk.utils.sys.stdin.isatty", return_value=True), \
             patch("sima_cli.sdk.model_compiler.inquirer.select", return_value=unittest.mock.Mock(execute=unittest.mock.Mock(return_value="skip"))), \
             patch("sima_cli.sdk.utils.subprocess.run", side_effect=[read_result, unittest.mock.Mock(returncode=0, stdout="x86_64\n")]) as run, \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            ensure_model_sdk_extension_installed("container", "docker")

        self.assertEqual(run.call_count, 2)
        run_command.assert_not_called()

    def test_model_sdk_extension_installs_for_neat_elxr_image(self):
        sdk_release = "SDK Version = 2.0.0_Palette_SDK_neat_main_780365a\n"
        read_result = unittest.mock.Mock(returncode=0, stdout=sdk_release)

        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
             patch("sima_cli.sdk.model_compiler.inquirer.select", return_value=unittest.mock.Mock(execute=unittest.mock.Mock(return_value="online"))), \
             patch("sima_cli.sdk.utils.sys.stdin.isatty", return_value=True), \
             patch("sima_cli.sdk.utils.sys.stdout.isatty", return_value=True), \
             patch("sima_cli.sdk.utils.subprocess.run", side_effect=[read_result, unittest.mock.Mock(returncode=0, stdout="x86_64\n")]) as run, \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            ensure_model_sdk_extension_installed("container", "docker")

        run.assert_any_call(
            ["docker", "exec", "container", "cat", "/etc/sdk-release"],
            text=True,
            capture_output=True,
            check=False,
        )
        install_script = run_command.call_args_list[-1].args[0][-1]
        prepare_script = run_command.call_args_list[-2].args[0][-1]
        self.assertIn("export HOME=/home/docker", install_script)
        self.assertIn("export SIMA_CLI_AUTO_ACCEPT_UPDATE=1", install_script)
        self.assertIn("export PATH=\"$HOME/.sima-cli/.venv/bin:$HOME/.local/bin:$PATH\"", install_script)
        self.assertIn("SIMA_CLI_BIN=\"$HOME/.sima-cli/.venv/bin/sima-cli\"", install_script)
        self.assertIn("/etc/sudoers.d/sima-cli-user", prepare_script)
        self.assertIn("'docker ALL=(ALL:ALL) NOPASSWD:ALL'", prepare_script)
        self.assertIn("sudo -n true", install_script)
        self.assertLess(install_script.index("sudo -n true"), install_script.index('"$SIMA_CLI_BIN" install'))
        for command in run_command.call_args_list:
            script = command.args[0][-1]
            self.assertNotIn("chown", script)
            self.assertNotIn("trap ", script)
            self.assertNotIn("su -s", script)
        self.assertIn("\"$SIMA_CLI_BIN\" install -v 2.0.0 tools/model-compiler/amd64", install_script)
        self.assertNotIn("libllvm", install_script)
        self.assertEqual(run_command.call_args_list, [
            unittest.mock.call([
                "docker",
                "exec",
                "-it",
                "-u",
                "docker",
                "container",
                "bash",
                "-lc",
                "export SIMA_CLI_AUTO_ACCEPT_UPDATE=1; sima-cli login",
            ]),
            unittest.mock.call([
                "docker",
                "exec",
                "-u",
                "root",
                "container",
                "bash",
                "-lc",
                unittest.mock.ANY,
            ]),
            unittest.mock.call([
                "docker", "exec", "-u", "docker", "container", "bash", "-lc",
                unittest.mock.ANY,
            ]),
        ])

    def test_model_sdk_extension_installs_aarch64_for_2_1_1(self):
        sdk_release = "SDK Version = 2.1.1_Palette_SDK_neat_main_780365a\n"
        read_result = unittest.mock.Mock(returncode=0, stdout=sdk_release)

        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
             patch("sima_cli.sdk.utils.sys.stdin.isatty", return_value=True), \
             patch("sima_cli.sdk.model_compiler.inquirer.select", return_value=unittest.mock.Mock(execute=unittest.mock.Mock(return_value="online"))), \
             patch("sima_cli.sdk.utils.subprocess.run", side_effect=[read_result, unittest.mock.Mock(returncode=0, stdout="aarch64\n")]), \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            ensure_model_sdk_extension_installed("container", "docker")

        self.assertEqual(
            run_command.call_args_list[-1],
            unittest.mock.call([
                "docker",
                "exec",
                "-u",
                "docker",
                "container",
                "bash",
                "-lc",
                unittest.mock.ANY,
            ]),
        )
        self.assertIn(
            "\"$SIMA_CLI_BIN\" install -v 2.1.1 tools/model-compiler/arm64",
            run_command.call_args_list[-1].args[0][-1],
        )
        self.assertIn(
            "sudo -n true",
            run_command.call_args_list[-1].args[0][-1],
        )

    def test_model_sdk_extension_uses_vulcan_for_2_1_3_on_amd64(self):
        sdk_release = "SDK Version = 2.1.3_Palette_SDK_neat_main_780365a\n"
        read_result = unittest.mock.Mock(returncode=0, stdout=sdk_release)

        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:2.1.3"), \
             patch("sima_cli.sdk.utils.sys.stdin.isatty", return_value=True), \
             patch("sima_cli.sdk.model_compiler.inquirer.select", return_value=unittest.mock.Mock(execute=unittest.mock.Mock(return_value="online"))), \
             patch("sima_cli.sdk.utils.subprocess.run", side_effect=[read_result, unittest.mock.Mock(returncode=0, stdout="x86_64\n")]), \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            ensure_model_sdk_extension_installed("container", "docker")

        install_script = run_command.call_args_list[-1].args[0][-1]
        self.assertEqual(run_command.call_count, 2)
        self.assertIn(
            '"$SIMA_CLI_BIN" neat install model-compiler/amd64@v2.1.3.1',
            install_script,
        )
        self.assertNotIn("sima-cli login", install_script)
        self.assertNotIn("tools/model-compiler", install_script)

    def test_model_sdk_extension_rejects_unmapped_sdk(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:2.2.0"), \
             patch("sima_cli.sdk.utils.subprocess.run", side_effect=[
                 Mock(returncode=0, stdout="SDK Version = 2.2.0_Palette_SDK_neat_main_abc\n"),
                 Mock(returncode=0, stdout="aarch64\n")]), \
             patch("sima_cli.sdk.utils.run_command") as run:
            with self.assertRaisesRegex(click.ClickException, "No Model Compiler compatibility mapping for SDK 2.2.0"):
                ensure_model_sdk_extension_installed("container", "docker", auto_install=True)
        run.assert_not_called()

    def test_model_sdk_extension_auto_installs_without_prompt(self):
        sdk_release = "SDK Version = 2.0.0_Palette_SDK_neat_main_780365a\n"
        read_result = unittest.mock.Mock(returncode=0, stdout=sdk_release)

        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
             patch("sima_cli.sdk.utils.sys.stdin.isatty", return_value=True), \
             patch("sima_cli.sdk.model_compiler.inquirer.select") as prompt, \
             patch("sima_cli.sdk.utils.subprocess.run", side_effect=[read_result, unittest.mock.Mock(returncode=0, stdout="x86_64\n")]), \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            ensure_model_sdk_extension_installed("container", "docker", auto_install=True)

        prompt.assert_not_called()
        self.assertEqual(run_command.call_count, 2)

    def test_edgematic_studio_choice_honours_the_skip_option(self):
        with patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"):
            self.assertEqual(
                resolve_edgematic_studio_choice(skip_requested=True),
                (False, False),
            )

    def test_edgematic_studio_choice_honours_the_positive_options(self):
        with patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
             patch("sima_cli.sdk.utils.yes_no_prompt") as prompt:
            self.assertEqual(
                resolve_edgematic_studio_choice(install_requested=True, interactive=False),
                (True, True),
            )
            # Port only: the mapping is published for a hand-rolled install.
            self.assertEqual(
                resolve_edgematic_studio_choice(port_only=True, interactive=False),
                (False, True),
            )

        prompt.assert_not_called()

    def test_edgematic_studio_choice_skips_unsupported_host_platform(self):
        with patch("sima_cli.sdk.utils.platform.machine", return_value="riscv64"), \
             patch("sima_cli.sdk.utils.yes_no_prompt") as prompt:
            self.assertEqual(
                resolve_edgematic_studio_choice(install_requested=True),
                (False, False),
            )

        prompt.assert_not_called()

    def test_edgematic_studio_skips_non_neat_image(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="artifacts.eng.sima.ai/elxr:2.1.0"), \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            ensure_edgematic_studio_installed("container", "docker")

        run_command.assert_not_called()

    def test_edgematic_studio_skips_unsupported_host_platform(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:latest"), \
             patch("sima_cli.sdk.utils.platform.machine", return_value="riscv64"), \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            ensure_edgematic_studio_installed("container", "docker")

        run_command.assert_not_called()

    def test_edgematic_studio_installs_from_vulcan_without_login(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:latest"), \
             patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
             patch("sima_cli.sdk.utils.run_command") as run_command, \
             patch("sima_cli.sdk.utils._activate_edgematic_studio") as activate:
            ensure_edgematic_studio_installed("container", "docker", uid=1000, gid=1000)

        self.assertEqual(run_command.call_count, 1)
        install_script = run_command.call_args_list[-1].args[0][-1]
        self.assertIn('"$SIMA_CLI_BIN" neat install edgematic-studio/amd64@main', install_script)
        # Vulcan artifacts are unauthenticated.
        self.assertNotIn("sima-cli login", install_script)
        self.assertIn("export HOME=/home/docker", install_script)
        self.assertIn("/etc/sudoers.d/sima-cli-user", install_script)
        self.assertIn("su -s /bin/bash docker -c", install_script)
        self.assertIn("trap cleanup_edgematic_studio_install EXIT", install_script)
        self.assertIn("chown -R 1000:1000", install_script)
        self.assertLess(
            install_script.index("sudo -n true"),
            install_script.index('"$SIMA_CLI_BIN" neat install edgematic-studio/amd64@main'),
        )
        activate.assert_called_once_with("container", "docker")

    def test_edgematic_studio_reports_install_outcome(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:latest"), \
             patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._activate_edgematic_studio"):
            self.assertTrue(ensure_edgematic_studio_installed("container", "docker"))

        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:latest"), \
             patch("sima_cli.sdk.utils.platform.machine", return_value="riscv64"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._activate_edgematic_studio"):
            self.assertFalse(ensure_edgematic_studio_installed("container", "docker"))

        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="artifacts.eng.sima.ai/elxr:2.1.0"), \
             patch("sima_cli.sdk.utils.run_command"):
            self.assertFalse(ensure_edgematic_studio_installed("container", "docker"))

    def test_edgematic_studio_install_failure_is_not_fatal(self):
        # Studio is on by default, so a failed download must not end the SDK setup.
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:latest"), \
             patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
             patch("sima_cli.sdk.utils.run_command", return_value=False) as run_command, \
             patch("sima_cli.sdk.utils._activate_edgematic_studio") as activate, \
             patch("builtins.print") as printed:
            self.assertFalse(ensure_edgematic_studio_installed("container", "docker"))

        self.assertFalse(run_command.call_args.kwargs["fatal"])
        activate.assert_not_called()
        output = "\n".join(str(call.args[0]) for call in printed.call_args_list if call.args)
        self.assertIn("Edgematic Studio installation failed", output)
        self.assertIn("sima-cli neat install edgematic-studio/amd64@main", output)

    def test_configure_container_installs_edgematic_studio_only_when_told_to(self):
        def run_configure(**kwargs):
            with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
                 patch("sima_cli.sdk.utils.run_command"), \
                 patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
                 patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
                 patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed"), \
                 patch("sima_cli.sdk.utils.ensure_edgematic_studio_installed", return_value=True) as studio, \
                 patch("sima_cli.sdk.utils._sync_codex_skills"), \
                 patch("sima_cli.sdk.utils.install_neat_playbooks"), \
                 patch("sima_cli.sdk.utils.ensure_codex_vscode_extension_installed"):
                from sima_cli.sdk.utils import configure_container

                return configure_container("container", noninteractive=True, **kwargs), studio

        # The caller resolved the default already; configure_container only follows it.
        installed, studio = run_configure()
        self.assertFalse(installed)
        studio.assert_not_called()

        installed, studio = run_configure(install_edgematic_studio=True)
        self.assertTrue(installed)
        studio.assert_called_once()

    def test_yes_no_prompt_takes_enter_as_the_shown_default(self):
        from sima_cli.sdk.utils import yes_no_prompt

        # Enter used to be honoured only for Y/n, so a y/N prompt looped forever
        # calling it invalid.
        with patch("builtins.input", return_value=""):
            self.assertTrue(yes_no_prompt("go?"))
            self.assertFalse(yes_no_prompt("go?", default_yes=False))

        with patch("builtins.input", return_value="y"):
            self.assertTrue(yes_no_prompt("go?", default_yes=False))
        with patch("builtins.input", return_value="n"):
            self.assertFalse(yes_no_prompt("go?"))

    def test_configure_container_relays_a_failed_edgematic_studio_install(self):
        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed"), \
             patch("sima_cli.sdk.utils.ensure_edgematic_studio_installed", return_value=False), \
             patch("sima_cli.sdk.utils._sync_codex_skills"), \
             patch("sima_cli.sdk.utils.install_neat_playbooks"), \
             patch("sima_cli.sdk.utils.ensure_codex_vscode_extension_installed"):
            from sima_cli.sdk.utils import configure_container

            # A selected extension failure must prevent setup's final success.
            with self.assertRaisesRegex(RuntimeError, "selected EdgeMatic Studio installation failed"):
                configure_container("container", noninteractive=True, install_edgematic_studio=True)

    def test_edgematic_studio_skips_playbooks_the_caller_already_installed(self):
        def install_script(**kwargs):
            with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:latest"), \
                 patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
                 patch("sima_cli.sdk.utils.run_command") as run_command, \
                 patch("sima_cli.sdk.utils._activate_edgematic_studio"):
                ensure_edgematic_studio_installed("container", "docker", **kwargs)
            return run_command.call_args_list[-1].args[0][-1]

        # Re-running the unforced upstream install would fail and report the
        # playbooks as missing when they are in fact already there.
        self.assertIn("EDGEMATIC_SKIP_NEAT_PLAYBOOKS=true", install_script(neat_playbooks_installed=True))
        self.assertNotIn("EDGEMATIC_SKIP_NEAT_PLAYBOOKS", install_script())

    def test_configure_container_tells_studio_the_playbooks_are_installed(self):
        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed"), \
             patch("sima_cli.sdk.utils._sync_codex_skills"), \
             patch("sima_cli.sdk.utils.install_neat_playbooks"), \
             patch("sima_cli.sdk.utils.ensure_codex_vscode_extension_installed"), \
             patch("sima_cli.sdk.utils.ensure_edgematic_studio_installed") as studio:
            from sima_cli.sdk.utils import configure_container

            configure_container("container", noninteractive=True, install_edgematic_studio=True)

        self.assertTrue(studio.call_args.kwargs["neat_playbooks_installed"])

    def test_edgematic_studio_installs_arm64_target_on_arm_host(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:latest"), \
             patch("sima_cli.sdk.utils.platform.machine", return_value="aarch64"), \
             patch("sima_cli.sdk.utils.run_command") as run_command, \
             patch("sima_cli.sdk.utils._activate_edgematic_studio"):
            ensure_edgematic_studio_installed("container", "docker")

        install_script = run_command.call_args_list[-1].args[0][-1]
        self.assertIn('"$SIMA_CLI_BIN" neat install edgematic-studio/arm64@main', install_script)

    def test_edgematic_studio_install_never_prompts(self):
        # The decision is settled before create, because it also fixes the port map.
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:latest"), \
             patch("sima_cli.sdk.utils.platform.machine", return_value="x86_64"), \
             patch("sima_cli.sdk.utils.yes_no_prompt") as prompt, \
             patch("sima_cli.sdk.utils.run_command") as run_command, \
             patch("sima_cli.sdk.utils._activate_edgematic_studio"):
            ensure_edgematic_studio_installed("container", "docker")

        prompt.assert_not_called()
        self.assertEqual(run_command.call_count, 1)

    def test_edgematic_studio_activation_uses_interactive_shell(self):
        from sima_cli.sdk.utils import _activate_edgematic_studio

        with patch("sima_cli.sdk.utils.subprocess.run", return_value=Mock(returncode=0, stdout="", stderr="")) as run, \
             patch("sima_cli.sdk.utils._edgematic_studio_responds", return_value=True):
            _activate_edgematic_studio("container", "devuser")

        self.assertEqual(
            run.call_args.args[0],
            [
                "docker", "exec", "-t", "-u", "devuser",
                # docker exec -u only falls back to the passwd entry when the
                # container carries no HOME of its own.
                "-e", "HOME=/home/devuser",
                "-e", "USER=devuser",
                "-e", "LOGNAME=devuser",
                "container", "bash", "-ic", "activate-edgematic-studio",
            ],
        )

    def test_edgematic_studio_not_started_when_it_never_answers(self):
        from sima_cli.sdk.utils import _activate_edgematic_studio

        with patch("sima_cli.sdk.utils.subprocess.run", return_value=Mock(returncode=0, stdout="", stderr="")), \
             patch("sima_cli.sdk.utils._edgematic_studio_responds", return_value=False), \
             patch("builtins.print") as printed:
            _activate_edgematic_studio("container", "devuser")

        output = "\n".join(str(call.args[0]) for call in printed.call_args_list if call.args)
        # The server daemonizes before binding, so exit 0 does not mean listening.
        self.assertNotIn("Edgematic Studio started.", output)
        self.assertIn("not answering", output)

    def test_edgematic_studio_readiness_probe_polls_the_version_endpoint(self):
        from sima_cli.sdk.utils import _edgematic_studio_responds

        with patch("sima_cli.sdk.utils.subprocess.run", return_value=Mock(returncode=0)) as run:
            self.assertTrue(_edgematic_studio_responds("container", "devuser"))

        argv = run.call_args.args[0]
        self.assertEqual(argv[:6], ["docker", "exec", "-u", "devuser", "container", "bash"])
        self.assertIn(f"http://127.0.0.1:{EDGEMATIC_STUDIO_CONTAINER_PORT}/version", argv[-1])

        with patch("sima_cli.sdk.utils.subprocess.run", return_value=Mock(returncode=1)):
            self.assertFalse(_edgematic_studio_responds("container", "devuser"))

    def test_edgematic_studio_activation_failure_is_not_fatal(self):
        from sima_cli.sdk.utils import _activate_edgematic_studio

        failure = Mock(returncode=127, stdout="", stderr="bash: activate-edgematic-studio: not found")
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=failure), \
             patch("builtins.print") as printed:
            _activate_edgematic_studio("container", "devuser")

        output = "\n".join(str(call.args[0]) for call in printed.call_args_list if call.args)
        self.assertIn("activate-edgematic-studio", output)

    def test_configure_container_skips_edgematic_studio_unless_asked(self):
        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed"), \
             patch("sima_cli.sdk.utils.ensure_edgematic_studio_installed") as studio, \
             patch("sima_cli.sdk.utils._sync_codex_skills"), \
             patch("sima_cli.sdk.utils.install_neat_playbooks"), \
             patch("sima_cli.sdk.utils.ensure_codex_vscode_extension_installed"):
            from sima_cli.sdk.utils import configure_container

            # -y alone does not decide it; setup resolves Studio before create.
            self.assertFalse(configure_container("container", yes_to_all=True))

        studio.assert_not_called()

    def test_configure_container_installs_edgematic_studio_last(self):
        calls = []

        def record(name):
            return lambda *a, **k: (calls.append(name), True)[1]

        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed", side_effect=record("model")), \
             patch("sima_cli.sdk.utils._sync_codex_skills", side_effect=record("codex-skills")), \
             patch("sima_cli.sdk.utils.install_neat_playbooks", side_effect=record("playbooks")), \
             patch("sima_cli.sdk.utils.ensure_codex_vscode_extension_installed", side_effect=record("vscode")), \
             patch("sima_cli.sdk.utils.ensure_edgematic_studio_installed", side_effect=record("studio")):
            from sima_cli.sdk.utils import configure_container

            configure_container("container", noninteractive=True, install_edgematic_studio=True)

        # Studio force-installs its own skills, so it must follow the generic sync.
        self.assertEqual(calls, ["model", "codex-skills", "playbooks", "vscode", "studio"])
        self.assertGreater(calls.index("studio"), calls.index("playbooks"))

    def test_configure_container_minimal_skips_edgematic_studio(self):
        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed"), \
             patch("sima_cli.sdk.utils.ensure_edgematic_studio_installed") as studio, \
             patch("sima_cli.sdk.utils._sync_codex_skills"), \
             patch("sima_cli.sdk.utils.install_neat_playbooks"):
            from sima_cli.sdk.utils import configure_container

            configure_container("container", minimal=True)

        studio.assert_not_called()

    def test_configure_container_skips_model_sdk_extension_when_requested(self):
        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed") as model_sdk, \
             patch("sima_cli.sdk.utils._sync_codex_skills"), \
             patch("sima_cli.sdk.utils.install_neat_playbooks"):
            from sima_cli.sdk.utils import configure_container

            configure_container("container", no_model_sdk=True)

        model_sdk.assert_not_called()

    def test_configure_container_minimal_skips_sima_cli_model_sdk_and_playbooks(self):
        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed") as sima_cli_install, \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed") as model_sdk, \
             patch("sima_cli.sdk.utils._sync_codex_skills"), \
             patch("sima_cli.sdk.utils.install_neat_playbooks") as playbooks:
            from sima_cli.sdk.utils import configure_container

            configure_container("container", minimal=True)

        sima_cli_install.assert_not_called()
        model_sdk.assert_not_called()
        playbooks.assert_not_called()

    def test_configure_container_uses_absolute_temp_files_for_user_mapping(self):
        copied_files = {}
        copied_file_parents = {}
        updated_group = ""

        def fake_run_command(cmd, *args, **kwargs):
            nonlocal updated_group
            if cmd[:2] == ["docker", "cp"]:
                src, dest = cmd[2], cmd[3]
                if src == "container:/etc/passwd":
                    Path(dest).write_text("root:x:0:0:root:/root:/bin/bash\n", encoding="utf-8")
                    copied_files["passwd"] = dest
                    copied_file_parents["passwd"] = Path(dest).parent.stat().st_mode & 0o777
                elif src == "container:/etc/shadow":
                    Path(dest).write_text("root:*:::::::\n", encoding="utf-8")
                    copied_files["shadow"] = dest
                    copied_file_parents["shadow"] = Path(dest).parent.stat().st_mode & 0o777
                elif src == "container:/etc/group":
                    Path(dest).write_text("root:x:0:\nsudo:x:27:\ndocker:x:900:\n", encoding="utf-8")
                    copied_files["group"] = dest
                    copied_file_parents["group"] = Path(dest).parent.stat().st_mode & 0o777
                elif dest == "container:/etc/group":
                    updated_group = Path(src).read_text(encoding="utf-8")
                else:
                    self.assertTrue(Path(src).is_absolute())
            return True

        with TemporaryDirectory() as home, \
             patch.dict(os.environ, {"HOME": home}), \
             patch("sima_cli.sdk.utils.check_os", return_value="macos"), \
             patch("sima_cli.sdk.utils.detect_current_user", return_value=("jimfan", 501, 20)), \
             patch("sima_cli.sdk.utils.run_command", side_effect=fake_run_command), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed"), \
             patch("sima_cli.sdk.utils._sync_codex_skills"), \
             patch("sima_cli.sdk.utils.install_neat_playbooks"):
            from sima_cli.sdk.utils import configure_container

            configure_container("container", no_model_sdk=True)

        self.assertEqual(set(copied_files), {"passwd", "shadow", "group"})
        self.assertEqual(set(copied_file_parents), {"passwd", "shadow", "group"})
        for path in copied_files.values():
            self.assertTrue(Path(path).is_absolute())
            self.assertEqual(os.path.commonpath([home, path]), home)
            self.assertTrue(Path(path).parent.name.startswith("sima-cli-sdk-"))
            self.assertFalse(Path(path).parent.name.startswith("."))
        for mode in copied_file_parents.values():
            self.assertEqual(mode, 0o755)
        self.assertIn("sudo:x:27:jimfan\n", updated_group)
        self.assertIn("docker:x:900:jimfan\n", updated_group)

    def test_install_neat_playbooks_skips_non_neat_image(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="artifacts.eng.sima.ai/elxr:2.1.0"), \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            install_neat_playbooks("container", "docker")

        run_command.assert_not_called()

    def test_install_neat_playbooks_runs_inside_neat_container(self):
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk-feature-devkit-sync:latest"), \
             patch("sima_cli.sdk.utils.run_command") as run_command:
            install_neat_playbooks("container", "docker")

        run_command.assert_called_once_with([
            "docker",
            "exec",
            "-u",
            "docker",
            "-e",
            "SIMA_CLI_AUTO_ACCEPT_UPDATE=1",
            "-e",
            "GITHUB_TOKEN",
            "container",
            "bash",
            "-lc",
            "cd /home/docker && sima-cli install gh:sima-neat/playbooks",
        ])

    def test_codex_vscode_extension_skips_when_openvscode_missing(self):
        missing_server = Mock(returncode=1)
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:2.1.2"), \
             patch("sima_cli.sdk.utils.subprocess.run", return_value=missing_server) as run, \
             patch("sima_cli.sdk.utils.yes_no_prompt") as prompt:
            ensure_codex_vscode_extension_installed("container", "docker", auto_install=True)

        self.assertEqual(run.call_count, 1)
        prompt.assert_not_called()

    def test_detects_code_server_before_openvscode(self):
        detected = Mock(returncode=0, stdout="code-server")
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=detected) as run:
            self.assertEqual(_container_code_ui_backend("container"), "code-server")

        detection_script = run.call_args.args[0][-1]
        self.assertLess(
            detection_script.index("/opt/code-server/bin/code-server"),
            detection_script.index("/opt/openvscode-server/bin/openvscode-server"),
        )

    def test_vscode_extension_uses_code_server_paths(self):
        server_available = Mock(returncode=0, stdout="code-server")
        manifest_missing = Mock(returncode=44)
        install_result = Mock(returncode=0, stdout="installed\n", stderr="")
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:3.0.0"), \
             patch("sima_cli.sdk.utils.subprocess.run", side_effect=[server_available, manifest_missing, manifest_missing, install_result]) as run:
            ensure_codex_vscode_extension_installed(
                "container", "docker", auto_install=True, uid=1000, gid=1000,
            )

        install_cmd = run.call_args_list[-1].args[0][-1]
        self.assertIn("/opt/code-server/bin/code-server", install_cmd)
        self.assertIn("/home/docker/.local/share/code-server/extensions", install_cmd)
        self.assertIn("/home/docker/.local/share/code-server/User/settings.json", install_cmd)
        self.assertIn("supervisorctl restart code-server", install_cmd)
        self.assertNotIn("/opt/openvscode-server", install_cmd)
        self.assertNotIn("--accept-server-license-terms", install_cmd)

    def test_vscode_extension_installs_neat_when_checklist_is_empty(self):
        server_available = Mock(returncode=0, stdout="openvscode")
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:2.1.2"), \
             patch("sima_cli.sdk.utils.subprocess.run", return_value=server_available) as run, \
             patch("sima_cli.sdk.utils.select_browser_extensions", return_value=[]) as select:
            ensure_codex_vscode_extension_installed("container", "docker")

        self.assertEqual(run.call_count, 2)
        script = run.call_args.args[0][-1]
        self.assertIn("sima-install-neat-extension", script)
        self.assertNotIn("--install-extension openai.chatgpt", script)
        self.assertNotIn("--install-extension anthropic.claude-code", script)
        select.assert_called_once_with(False, True)

    def test_codex_vscode_extension_auto_installs_without_prompt(self):
        server_available = Mock(returncode=0, stdout="openvscode")
        manifest_missing = Mock(returncode=44)
        install_result = Mock(returncode=0, stdout="installed\n", stderr="")
        with patch("sima_cli.sdk.utils._get_container_image_ref", return_value="ghcr.io/sima-neat/sdk:2.1.2"), \
             patch("sima_cli.sdk.utils.subprocess.run", side_effect=[server_available, manifest_missing, install_result]) as run, \
             patch("sima_cli.sdk.utils.yes_no_prompt") as prompt:
            ensure_codex_vscode_extension_installed(
                "container",
                "docker",
                auto_install=True,
                uid=1000,
                gid=1000,
            )

        prompt.assert_not_called()
        self.assertEqual(run.call_count, 3)
        install_cmd = run.call_args_list[-1].args[0]
        self.assertEqual(install_cmd[:5], ["docker", "exec", "-u", "root", "container"])
        self.assertIn("Installing SiMa Neat extension: sdk/vscode-extension", install_cmd[-1])
        self.assertIn("neat install --install-dir \"$NEAT_EXTENSION_INSTALL_DIR\" sdk/vscode-extension", install_cmd[-1])
        self.assertIn("/home/docker/vscode-extension-installation", install_cmd[-1])
        self.assertIn("SIMA_INSTALL_CONTEXT=1", install_cmd[-1])
        self.assertIn("Installing downloaded SiMa Neat VSIX with OpenVSCode Server.", install_cmd[-1])
        self.assertIn("--install-extension \"$NEAT_EXTENSION_INSTALL_DIR/sima-neat.vsix\"", install_cmd[-1])
        self.assertIn("/opt/sima-cli/venv/bin/sima-cli", install_cmd[-1])
        self.assertIn("--install-extension anthropic.claude-code@2.1.266", install_cmd[-1])
        self.assertIn("--install-extension openai.chatgpt@26.5825.51511", install_cmd[-1])
        self.assertIn("Installing Claude extension: anthropic.claude-code", install_cmd[-1])
        self.assertIn("Installing Codex extension: openai.chatgpt", install_cmd[-1])
        self.assertIn("find /opt/openvscode-server/extensions -maxdepth 1 -type d -name 'anthropic.claude-code-*'", install_cmd[-1])
        self.assertIn("find /opt/openvscode-server/extensions -maxdepth 1 -type d -name 'openai.chatgpt-*'", install_cmd[-1])
        self.assertIn("chown -R 1000:1000 /home/docker/.openvscode-server/extensions", install_cmd[-1])
        self.assertIn("extensions.supportNodeGlobalNavigator", install_cmd[-1])
        self.assertIn("/home/docker/.openvscode-server/data/User/settings.json", install_cmd[-1])
        self.assertIn("/home/docker/.openvscode-server/data/Machine/settings.json", install_cmd[-1])
        self.assertNotIn("codexViewContainer", install_cmd[-1])
        self.assertNotIn("secondarySidebar", install_cmd[-1])
        self.assertIn("supervisorctl restart openvscode-server", install_cmd[-1])

    def test_configure_container_skips_codex_extension_for_minimal(self):
        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed"), \
             patch("sima_cli.sdk.utils._sync_codex_skills"), \
             patch("sima_cli.sdk.utils.install_neat_playbooks"), \
             patch("sima_cli.sdk.utils.ensure_codex_vscode_extension_installed") as codex_extension:
            from sima_cli.sdk.utils import configure_container

            configure_container("container", minimal=True)

        codex_extension.assert_not_called()

    def test_configure_container_all_extensions_auto_installs_without_prompt(self):
        with patch("sima_cli.sdk.utils.check_os", return_value="windows"), \
             patch("sima_cli.sdk.utils.run_command"), \
             patch("sima_cli.sdk.utils._copy_sima_cli_auth_cache_to_container"), \
             patch("sima_cli.sdk.utils.ensure_sima_cli_installed"), \
             patch("sima_cli.sdk.utils.ensure_model_sdk_extension_installed"), \
             patch("sima_cli.sdk.utils._sync_codex_skills"), \
             patch("sima_cli.sdk.utils.install_neat_playbooks"), \
             patch("sima_cli.sdk.utils.ensure_codex_vscode_extension_installed") as codex_extension:
            from sima_cli.sdk.utils import configure_container

            configure_container("container", yes_to_all=True, all_extensions=True)

        codex_extension.assert_called_once()
        self.assertTrue(codex_extension.call_args.kwargs["all_extensions"])
        self.assertFalse(codex_extension.call_args.kwargs["allow_prompt"])

    def test_sudoers_drop_in_uses_sudoers_d_without_replacing_base_file(self):
        script = _sudoers_drop_in_script("ji.fan")

        self.assertIn("/etc/sudoers.d/sima-cli-user", script)
        self.assertIn("'ji.fan ALL=(ALL:ALL) NOPASSWD:ALL'", script)
        self.assertIn("#includedir /etc/sudoers.d", script)
        self.assertIn(">> /etc/sudoers", script)
        self.assertNotIn("echo 'ji.fan ALL=(ALL) NOPASSWD:ALL' >> /etc/sudoers", script)
        self.assertNotIn("chown", script)

    def test_append_unique_line_preserves_existing_last_line_without_newline(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "passwd"
            path.write_text("root:x:0:0:root:/root:/bin/bash", encoding="utf-8")

            _append_unique_line(str(path), "ji.fan:x:841037974:841037974::/home/ji.fan:/bin/bash")
            _append_unique_line(str(path), "ji.fan:x:841037974:841037974::/home/ji.fan:/bin/bash")

            self.assertEqual(
                path.read_text(encoding="utf-8"),
                "root:x:0:0:root:/root:/bin/bash\n"
                "ji.fan:x:841037974:841037974::/home/ji.fan:/bin/bash\n",
            )

    def test_ensure_passwd_user_prioritizes_host_user_when_uid_collides_with_ubuntu(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "passwd"
            path.write_text(
                "root:x:0:0:root:/root:/bin/bash\n"
                "ubuntu:x:1000:1000:Ubuntu:/home/ubuntu:/bin/bash\n",
                encoding="utf-8",
            )

            _ensure_passwd_user(str(path), "jim", 1000, 1000)

            self.assertEqual(
                path.read_text(encoding="utf-8"),
                "root:x:0:0:root:/root:/bin/bash\n"
                "jim:x:1000:1000::/home/jim:/bin/bash\n"
                "ubuntu:x:1000:1000:Ubuntu:/home/ubuntu:/bin/bash\n",
            )

    def test_ensure_shadow_user_replaces_existing_host_user_entry(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "shadow"
            path.write_text(
                "root:*:::::::\n"
                "jim:old:::::::\n"
                "ubuntu:*:::::::\n",
                encoding="utf-8",
            )

            _ensure_shadow_user(str(path), "jim")

            self.assertEqual(
                path.read_text(encoding="utf-8"),
                "root:*:::::::\n"
                "ubuntu:*:::::::\n"
                "jim:$6$hash$placeholder:::::::\n",
            )

    def test_configure_group_file_adds_primary_group_docker_and_sudo_membership(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "group"
            path.write_text(
                "root:x:0:\n"
                "sudo:x:27:\n"
                "ubuntu:x:1000:\n"
                "docker:x:999:existing",
                encoding="utf-8",
            )

            _configure_group_file(str(path), "jim", 1000)

            self.assertEqual(
                path.read_text(encoding="utf-8"),
                "root:x:0:\n"
                "sudo:x:27:jim\n"
                "jim:x:1000:\n"
                "ubuntu:x:1000:\n"
                "docker:x:999:existing,jim\n",
            )

    def test_bash_profile_repair_sources_bashrc_for_login_shells(self):
        script = _bash_profile_sources_bashrc_script("jim", 1000, 1000)

        self.assertIn("profile=/home/jim/.bash_profile", script)
        self.assertIn("bashrc=/home/jim/.bashrc", script)
        self.assertIn('touch "$bashrc"', script)
        self.assertIn('if [ -f "$HOME/.bashrc" ]; then', script)
        self.assertIn('. "$HOME/.bashrc"', script)
        self.assertIn('chown 1000:1000 "$home" "$profile" "$bashrc"', script)

    def test_prompt_multi_select_accepts_modelsdk_display_name(self):
        with patch("builtins.print"), patch("builtins.input", return_value="ModelSDK"):
            self.assertEqual(prompt_multi_select(baseline_present=True), ["modelsdk"])

    def test_installer_profile_bootstrap_runs_before_alias_setup(self):
        installer = Path("scripts/install/linux-mac.sh").read_text(encoding="utf-8")

        self.assertIn("ensure_bashrc_sourced_from_profile()", installer)
        self.assertLess(
            installer.index('ensure_bashrc_sourced_from_profile "$RC_FILE"'),
            installer.index('add_venv_path "$RC_FILE"'),
        )
        self.assertLess(
            installer.index('ensure_bashrc_sourced_from_profile "$RC_FILE"'),
            installer.index('add_aliases "$RC_FILE"'),
        )

    @unittest.skipIf(os.name == "nt", "POSIX shell required")
    def test_installer_picks_shell_config_from_login_shell(self):
        installer = Path("scripts/install/linux-mac.sh").read_text(encoding="utf-8")
        block = installer[
            installer.index('if $is_palette_sdk || $is_elxr; then\n    RC_FILE='):
            installer.index('ensure_bashrc_sourced_from_profile "$RC_FILE"')
        ]
        flags = "is_palette_sdk=false; is_elxr=false; is_devkit=false; "
        cases = [
            ("", "/bin/zsh", "darwin23", [".profile"], ".zshrc"),
            ("", "/bin/bash", "darwin23", [], ".bash_profile"),
            ("", "/bin/bash", "darwin23", [".profile"], ".profile"),
            ("", "/bin/bash", "darwin23", [".bash_login", ".profile"], ".bash_login"),
            ("", "/bin/bash", "darwin23", [".bash_profile", ".profile"], ".bash_profile"),
            ("", "/usr/local/bin/fish", "darwin23", [".profile"], ".zshrc"),
            ("", "", "darwin23", [], ".zshrc"),
            ("", "/usr/bin/zsh", "linux-gnu", [], ".zshrc"),
            ("is_palette_sdk=true; ", "/usr/bin/zsh", "linux-gnu", [], ".bash_profile"),
            ("is_elxr=true; ", "/usr/bin/zsh", "linux-gnu", [], ".bash_profile"),
            ("is_devkit=true; ", "/usr/bin/zsh", "linux-gnu", [], ".bashrc"),
        ]
        for env_flag, shell, ostype, existing, expected in cases:
            with self.subTest(env_flag=env_flag, shell=shell, existing=existing), TemporaryDirectory() as home:
                for name in existing:
                    Path(home, name).touch()
                chosen = subprocess.run(
                    ["bash", "-c", flags + env_flag + block + 'printf %s "$RC_FILE"'],
                    env={"HOME": home, "SHELL": shell, "OSTYPE": ostype, "PATH": os.environ["PATH"]},
                    stdout=subprocess.PIPE, universal_newlines=True, check=True,
                ).stdout
                self.assertEqual(chosen, os.path.join(home, expected))

    def test_linux_installer_skips_apt_when_python_venv_and_pip_are_ready(self):
        installer = Path("scripts/install/linux-mac.sh").read_text(encoding="utf-8")

        self.assertIn("python_venv_and_pip_ready()", installer)
        self.assertIn('python3 -m venv "$tmp_dir/venv"', installer)
        self.assertIn('"$tmp_dir/venv/bin/python" -m pip --version', installer)
        self.assertIn("python3 venv and pip are already available; skipping apt", installer)
        self.assertIn("DPkg::Lock::Timeout=120", installer)
        self.assertLess(
            installer.index("elif python_venv_and_pip_ready; then"),
            installer.index("sudo apt-get install -y -o DPkg::Lock::Timeout=120"),
        )

    def test_installers_use_only_supported_sdk_aliases(self):
        shell_installer = Path("scripts/install/linux-mac.sh").read_text(encoding="utf-8")
        python_installer = Path("scripts/install/install.py").read_text(encoding="utf-8")

        self.assertIn("ALIAS_NAMES=( sima-cli sdk sima-neat )", shell_installer)
        self.assertIn('"sima-neat": "sima-cli sdk neat"', python_installer)
        self.assertNotIn('"modelsdk": "sima-cli sdk model"', python_installer)
        self.assertNotIn('"mpk": "sima-cli sdk mpk"', python_installer)
        self.assertNotIn('"yocto": "sima-cli sdk yocto"', python_installer)
        self.assertNotIn('"elxr": "sima-cli sdk elxr"', python_installer)

    def test_prepare_log_host_dir_makes_directory_container_writable(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "logs" / "supervisor"

            _prepare_log_host_dir(str(path))

            self.assertTrue(path.is_dir())
            self.assertEqual(path.stat().st_mode & 0o777, 0o777)

    def test_docker_user_mapping_error_matches_lookup_failure_only(self):
        self.assertTrue(
            is_docker_user_mapping_error(
                "unable to find user jimfan: no matching entries in passwd file"
            )
        )
        self.assertFalse(is_docker_user_mapping_error("bash: eixt: command not found"))

    def test_container_user_mapping_unavailable_probes_docker_user(self):
        failed = Mock(
            returncode=1,
            stdout="",
            stderr="unable to find user jimfan: no matching entries in passwd file",
        )
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=failed) as run:
            self.assertTrue(container_user_mapping_unavailable("sdk", "jimfan"))

        run.assert_called_once_with(
            ["docker", "exec", "-u", "jimfan", "sdk", "true"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    def test_container_user_mapping_available_when_probe_succeeds_after_shell_error(self):
        succeeded = Mock(returncode=0, stdout="", stderr="")
        with patch("sima_cli.sdk.utils.subprocess.run", return_value=succeeded):
            self.assertFalse(container_user_mapping_unavailable("sdk", "jimfan"))

    def test_exec_container_cmd_does_not_retry_normal_shell_failure_without_user_mapping_error(self):
        with patch("sima_cli.sdk.cmdexec.get_all_containers", return_value=[{"Names": "sdk"}]), \
             patch("sima_cli.sdk.cmdexec.container_matches_sdk_keyword", return_value=True), \
             patch("sima_cli.sdk.cmdexec.check_os", return_value="macos"), \
             patch("sima_cli.sdk.cmdexec.detect_current_user", return_value=("jimfan", 1000, 1000)), \
             patch("sima_cli.sdk.cmdexec.container_user_mapping_unavailable", return_value=False) as unavailable, \
             patch(
                 "sima_cli.sdk.cmdexec.subprocess.run",
                 return_value=Mock(returncode=127),
             ) as run:
            with self.assertRaises(SystemExit) as raised:
                exec_container_cmd(None, "neat", "eixt")

        self.assertEqual(raised.exception.code, 127)
        self.assertEqual(run.call_count, 1)
        unavailable.assert_called_once_with("sdk", "jimfan")

    def test_exec_container_cmd_retries_only_when_user_mapping_probe_fails(self):
        with patch("sima_cli.sdk.cmdexec.get_all_containers", return_value=[{"Names": "sdk"}]), \
             patch("sima_cli.sdk.cmdexec.container_matches_sdk_keyword", return_value=True), \
             patch("sima_cli.sdk.cmdexec.check_os", return_value="macos"), \
             patch("sima_cli.sdk.cmdexec.detect_current_user", return_value=("jimfan", 1000, 1000)), \
             patch("sima_cli.sdk.cmdexec.container_user_mapping_unavailable", return_value=True), \
             patch(
                 "sima_cli.sdk.cmdexec.subprocess.run",
                 side_effect=[Mock(returncode=127), Mock(returncode=0)],
             ) as run:
            exec_container_cmd(None, "neat", "eixt")

        self.assertEqual(
            run.call_args_list[0].args[0],
            ["docker", "exec", "-it", "-u", "jimfan", "sdk", "bash", "-lc", "eixt"],
        )
        self.assertEqual(
            run.call_args_list[1].args[0],
            ["docker", "exec", "-it", "sdk", "bash", "-lc", "eixt"],
        )

    def test_exec_container_cmd_selects_one_of_multiple_running_containers(self):
        containers = [
            {"Names": "ghcr.io-sima-neat-sdk-v2.1.2"},
            {"Names": "ghcr.io-sima-neat-sdk-v2.1.3"},
        ]
        selected_name = "ghcr.io-sima-neat-sdk-v2.1.3"
        with patch("sima_cli.sdk.cmdexec.get_all_containers", return_value=containers), \
             patch("sima_cli.sdk.cmdexec.select_containers", return_value=selected_name) as select, \
             patch("sima_cli.sdk.cmdexec.check_os", return_value="windows"), \
             patch("sima_cli.sdk.cmdexec.subprocess.run", return_value=Mock(returncode=0)) as run:
            exec_container_cmd(None, "neat")

        select.assert_called_once_with(containers, single_select=True)
        run.assert_called_once_with(
            ["docker", "exec", "-it", selected_name, "bash", "-l"],
            check=False,
        )


def _fake_proc(returncode=0, stdout="", stderr=""):
    proc = Mock()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = stderr
    return proc


class TestRefreshNeatCertificates(unittest.TestCase):
    """Re-issue the mounted /sdk-cert cert on re-point when missing or SAN-stale."""

    def setUp(self):
        from sima_cli.sdk import neat as neat_module
        self.neat = neat_module
        self.tmp = TemporaryDirectory()
        self.workspace = self.tmp.name
        self.container = "neat-sdk-latest"
        self.cert_dir = Path(self.workspace) / f".{self.container}" / "sdk-cert"
        self.cert_dir.mkdir(parents=True)
        self.cert_file = self.cert_dir / "neat-sdk.pem"
        self.cert_file.write_text("dummy-cert")

    def tearDown(self):
        self.tmp.cleanup()

    def test_backfills_mounted_ca_without_reissuing_when_no_host_ip(self):
        mounted = Path(self.workspace) / "original-mounted-certs"
        with patch.object(self.neat, "_container_sdk_cert_dir", return_value=mounted), \
             patch.object(self.neat, "publish_browser_ca") as publish, \
             patch.object(self.neat, "_ensure_certificates") as ensure:
            self.assertFalse(
                self.neat.refresh_neat_certificates(self.workspace, self.container, {})
            )
            publish.assert_called_once_with(mounted)
            ensure.assert_not_called()

    def test_noop_when_cert_already_covers_host(self):
        with patch.object(self.neat, "_container_sdk_cert_dir", return_value=self.cert_dir), \
             patch.object(self.neat, "_cert_covers_hosts", return_value=True), \
             patch.object(self.neat, "_ensure_certificates") as ensure:
            self.assertFalse(
                self.neat.refresh_neat_certificates(
                    self.workspace, self.container, {"host_ip": "10.0.0.88"}
                )
            )
            ensure.assert_not_called()

    def test_reissues_when_host_ip_not_covered(self):
        with patch.object(self.neat, "_container_sdk_cert_dir", return_value=self.cert_dir), \
             patch.object(self.neat, "_cert_covers_hosts", return_value=False), \
             patch.object(self.neat, "_ensure_certificates") as ensure:
            self.assertTrue(
                self.neat.refresh_neat_certificates(
                    self.workspace, self.container, {"host_ip": "10.0.0.88"},
                    yes_to_all=True, noninteractive=True,
                )
            )
            ensure.assert_called_once()
            self.assertEqual(ensure.call_args.args[0], self.cert_dir)

    def test_generates_when_cert_absent(self):
        self.cert_file.unlink()
        with patch.object(self.neat, "_container_sdk_cert_dir", return_value=self.cert_dir), \
             patch.object(self.neat, "_cert_covers_hosts") as covers, \
             patch.object(self.neat, "_ensure_certificates") as ensure:
            self.assertTrue(
                self.neat.refresh_neat_certificates(
                    self.workspace, self.container, {"host_ip": "10.0.0.88"}
                )
            )
            ensure.assert_called_once()
            covers.assert_not_called()  # no cert to inspect

    def test_uses_container_mount_source_not_invocation_workspace(self):
        # The container's /sdk-cert is mounted from the workspace used at
        # `docker run`; re-issuing must target THAT dir, not one rebuilt from a
        # different workspace passed on this invocation.
        mounted = Path(self.tmp.name) / "orig-ws" / f".{self.container}" / "sdk-cert"
        mounted.mkdir(parents=True)
        other_workspace = str(Path(self.tmp.name) / "different-ws")
        with patch.object(self.neat, "_container_sdk_cert_dir", return_value=mounted), \
             patch.object(self.neat, "_cert_covers_hosts", return_value=False), \
             patch.object(self.neat, "_ensure_certificates") as ensure:
            self.assertTrue(
                self.neat.refresh_neat_certificates(
                    other_workspace, self.container, {"host_ip": "10.0.0.88"}
                )
            )
            ensure.assert_called_once()
            self.assertEqual(ensure.call_args.args[0], mounted)  # mounted dir, not other_workspace

    def test_reissues_when_alternate_host_ip_missing(self):
        # Older cert covers the primary host_ip but NOT a newly discovered
        # alternate address (e.g. a VPN/tunnel IP) that is in the current host
        # list -- must re-issue rather than skip.
        san = ("X509v3 Subject Alternative Name:\n"
               "    DNS:localhost, IP Address:127.0.0.1, IP Address:10.0.0.88\n")
        with patch.object(self.neat, "_container_sdk_cert_dir", return_value=self.cert_dir), \
             patch.object(self.neat, "_collect_cert_hosts",
                          return_value=["localhost", "127.0.0.1", "10.0.0.88", "10.8.0.9"]), \
             patch("sima_cli.sdk.neat.subprocess.run", return_value=_fake_proc(stdout=san)), \
             patch.object(self.neat, "_ensure_certificates") as ensure:
            self.assertTrue(
                self.neat.refresh_neat_certificates(
                    self.workspace, self.container, {"host_ip": "10.0.0.88"}
                )
            )
            ensure.assert_called_once()

    def test_noop_when_all_current_hosts_covered(self):
        san = ("X509v3 Subject Alternative Name:\n"
               "    DNS:localhost, IP Address:127.0.0.1, IP Address:10.0.0.88, "
               "IP Address:10.8.0.9\n")
        with patch.object(self.neat, "_container_sdk_cert_dir", return_value=self.cert_dir), \
             patch.object(self.neat, "_collect_cert_hosts",
                          return_value=["localhost", "127.0.0.1", "10.0.0.88", "10.8.0.9"]), \
             patch("sima_cli.sdk.neat.subprocess.run", return_value=_fake_proc(stdout=san)), \
             patch.object(self.neat, "_ensure_certificates") as ensure:
            self.assertFalse(
                self.neat.refresh_neat_certificates(
                    self.workspace, self.container, {"host_ip": "10.0.0.88"}
                )
            )
            ensure.assert_not_called()

    def test_cert_covers_hosts_requires_all(self):
        san = ("X509v3 Subject Alternative Name:\n"
               "    DNS:localhost, IP Address:10.0.0.88, IP Address:10.8.0.9\n")
        with patch("sima_cli.sdk.neat.subprocess.run", return_value=_fake_proc(stdout=san)):
            self.assertTrue(self.neat._cert_covers_hosts(self.cert_file, ["10.0.0.88", "10.8.0.9"]))
            self.assertTrue(self.neat._cert_covers_hosts(self.cert_file, ["localhost", "10.0.0.88"]))
            self.assertFalse(self.neat._cert_covers_hosts(self.cert_file, ["10.0.0.88", "192.168.0.1"]))

    def test_cert_covers_hosts_false_when_openssl_missing(self):
        with patch("sima_cli.sdk.neat.subprocess.run", side_effect=OSError):
            self.assertFalse(self.neat._cert_covers_hosts(self.cert_file, ["10.0.0.88"]))

    def test_container_sdk_cert_dir_reads_mount_source(self):
        with patch("sima_cli.sdk.neat.subprocess.run",
                   return_value=_fake_proc(stdout="/home/u/ws/.neat-sdk-latest/sdk-cert\n")):
            self.assertEqual(
                self.neat._container_sdk_cert_dir("neat-sdk-latest"),
                Path("/home/u/ws/.neat-sdk-latest/sdk-cert"),
            )

    def test_container_sdk_cert_dir_none_when_no_mount(self):
        with patch("sima_cli.sdk.neat.subprocess.run", return_value=_fake_proc(stdout="")):
            self.assertIsNone(self.neat._container_sdk_cert_dir("neat-sdk-latest"))

    def test_cert_covers_host_parses_openssl_san(self):
        san = "X509v3 Subject Alternative Name:\n    IP Address:10.0.0.88, DNS:localhost\n"
        with patch("sima_cli.sdk.neat.subprocess.run", return_value=_fake_proc(stdout=san)):
            self.assertTrue(self.neat._cert_covers_host(self.cert_file, "10.0.0.88"))
            self.assertFalse(self.neat._cert_covers_host(self.cert_file, "10.0.0.99"))

    def test_cert_covers_host_requires_exact_ip_not_prefix(self):
        # A routed IP that is a prefix of an existing SAN entry must NOT count as
        # covered (192.168.1.5 vs IP Address:192.168.1.50), or a stale cert would
        # wrongly skip re-issue and leave a SAN mismatch.
        san = "X509v3 Subject Alternative Name:\n    IP Address:192.168.1.50, DNS:localhost\n"
        with patch("sima_cli.sdk.neat.subprocess.run", return_value=_fake_proc(stdout=san)):
            self.assertFalse(self.neat._cert_covers_host(self.cert_file, "192.168.1.5"))
            self.assertTrue(self.neat._cert_covers_host(self.cert_file, "192.168.1.50"))

    def test_cert_covers_host_false_when_openssl_missing(self):
        with patch("sima_cli.sdk.neat.subprocess.run", side_effect=OSError):
            self.assertFalse(self.neat._cert_covers_host(self.cert_file, "10.0.0.88"))


class TestCertHostCollection(unittest.TestCase):
    """The cert SAN must cover both LAN and VPN/tunnel IPs (valid VPN on/off)."""

    def setUp(self):
        from sima_cli.sdk import neat as neat_module
        self.neat = neat_module

    def test_san_includes_vpn_and_lan_ips(self):
        with patch.object(self.neat, "get_local_ip_candidates",
                          return_value=[("en0", "192.168.1.50")]), \
             patch.object(self.neat, "_collect_physical_ipv4s_for_certs",
                          return_value=["192.168.1.50"]), \
             patch.object(self.neat, "_collect_all_ipv4s_for_certs",
                          return_value=["192.168.1.50", "10.8.0.6"]):  # 10.8.0.6 = VPN
            hosts = self.neat._collect_cert_hosts({"host_ip": "10.8.0.6"})
        self.assertIn("192.168.1.50", hosts)
        self.assertIn("10.8.0.6", hosts)
        self.assertEqual(len(hosts), len(set(hosts)))  # deduped

    def test_all_collector_includes_vpn_excludes_loopback(self):
        if __import__("importlib").util.find_spec("psutil") is None:
            self.skipTest("psutil not installed")

        class _Addr:
            def __init__(self, family, address):
                self.family = family
                self.address = address
        fake = {
            "lo": [_Addr(socket.AF_INET, "127.0.0.1")],
            "en0": [_Addr(socket.AF_INET, "192.168.1.50")],
            "utun3": [_Addr(socket.AF_INET, "10.8.0.6")],   # VPN — included
        }
        with patch("psutil.net_if_addrs", return_value=fake):
            ips = self.neat._collect_all_ipv4s_for_certs()
        self.assertIn("192.168.1.50", ips)
        self.assertIn("10.8.0.6", ips)
        self.assertNotIn("127.0.0.1", ips)

if __name__ == "__main__":
    unittest.main()
