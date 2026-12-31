import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from goexport.commands import record
from goexport.services.recording_backends import create_recording_backend, obs
from goexport.services.recording_backends.base import CaptureArtifacts
from goexport.services.recording_backends.capturekit import CaptureKitBackend
from goexport.services.recording_backends.obs import (
    GOEXPORT_SCENE,
    OWNERSHIP_SLOT,
    REQUIRED_REQUESTS,
    OBSBackend,
)


def response(**kwargs):
    return SimpleNamespace(**kwargs)


class MacOSBackendSelectionTests(unittest.TestCase):
    def selected_backend(self, system, requested):
        args = Namespace(capture_backend=requested)
        with (
            patch.object(record.config, "SYSTEM", system),
            patch.object(record, "RecordingService") as service,
        ):
            record.record_video(args)
        return service.call_args.args[0].capture_backend

    def test_macos_records_with_obs_when_capturekit_is_requested(self):
        self.assertEqual(self.selected_backend("Darwin", "capturekit"), "obs")

    def test_other_systems_keep_the_requested_backend(self):
        self.assertEqual(self.selected_backend("Windows", "capturekit"), "capturekit")
        self.assertEqual(self.selected_backend("Linux", "obs"), "obs")


class OBSBackendTests(unittest.TestCase):
    def setUp(self):
        self.system = patch.object(obs.config, "SYSTEM", "Darwin")
        self.system.start()
        self.addCleanup(self.system.stop)
        self.args = Namespace(
            resolution=(1280, 720),
            obs_host="127.0.0.1",
            obs_port=4455,
            obs_profile="GoExport",
            obs_scene_collection="GoExport",
            obs_force_profile=False,
        )
        self.client = Mock()
        self.client.get_version.return_value = response(
            rpc_version=1, available_requests=list(REQUIRED_REQUESTS)
        )
        self.client.get_profile_list.return_value = response(
            current_profile_name="User", profiles=["User"]
        )
        self.client.get_scene_collection_list.return_value = response(
            current_scene_collection_name="User Scenes",
            scene_collections=["User Scenes"],
        )
        self.client.get_record_status.return_value = response(output_active=False)
        self.client.get_video_settings.return_value = response(
            base_width=1280,
            base_height=720,
            output_width=1280,
            output_height=720,
            fps_numerator=24,
            fps_denominator=1,
        )
        self.client.get_scene_list.return_value = response(scenes=[])
        self.client.get_input_kind_list.return_value = response(
            input_kinds=["screen_capture"]
        )
        self.client.get_input_list.return_value = response(inputs=[])
        self.client.get_input_properties_list_property_items.return_value = response(
            property_items=[
                {"itemName": "GoExport Recorder test — Chromium", "itemValue": 42}
            ]
        )
        self.client.get_scene_item_id.return_value = response(scene_item_id=7)

    def backend(self):
        return OBSBackend(
            self.args,
            Mock(),
            Path("ffmpeg"),
            "GoExport Recorder test",
            client_factory=Mock(return_value=self.client),
        )

    @staticmethod
    def create(name):
        return create_recording_backend(
            name,
            args=Namespace(),
            reporter=Mock(),
            ffmpeg_path=Path("ffmpeg"),
            window_title="title",
        )

    def test_factory_selects_capturekit_and_obs(self):
        self.assertIsInstance(self.create("capturekit"), CaptureKitBackend)
        self.assertIsInstance(self.create("obs"), OBSBackend)

    def test_factory_rejects_removed_pyscap_backend_with_migration(self):
        with self.assertRaisesRegex(ValueError, "removed.*capturekit"):
            self.create("pyscap")

    def test_obs_records_continuously_through_playback_start(self):
        backend = self.backend()
        backend.client = self.client
        backend.start()
        backend.before_playback()
        self.client.start_record.assert_called_once_with()
        self.client.stop_record.assert_not_called()

    def test_prepare_creates_persistent_resources_and_configures_video(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend = self.backend()
            backend.prepare(
                Mock(),
                Mock(),
                CaptureArtifacts(root / "video.mkv", root / "audio.wav", root / "obs"),
            )

        self.client.create_profile.assert_called_once_with("GoExport")
        self.client.remove_profile.assert_not_called()
        self.client.create_scene_collection.assert_called_once_with("GoExport")
        self.client.set_persistent_data.assert_called_once_with(
            "OBS_WEBSOCKET_DATA_REALM_PROFILE",
            OWNERSHIP_SLOT,
            {
                "owner": "GoExport",
                "version": 1,
                "sceneCollection": "GoExport",
            },
        )
        self.client.set_video_settings.assert_called_once_with(
            24, 1, 1280, 720, 1280, 720
        )
        for name, value in (
            ("BaseCX", "1280"),
            ("BaseCY", "720"),
            ("OutputCX", "1280"),
            ("OutputCY", "720"),
            ("FPSCommon", "24"),
        ):
            self.client.set_profile_parameter.assert_any_call("Video", name, value)
        self.client.set_profile_parameter.assert_any_call(
            "Output", "FilenameFormatting", f"goexport-{backend.run_id}"
        )
        settings = self.client.set_input_settings.call_args.args[1]
        self.assertEqual(settings["window"], 42)
        self.assertFalse(settings["show_cursor"])
        self.client.set_current_program_scene.assert_called_once_with(GOEXPORT_SCENE)
        transform = self.client.set_scene_item_transform.call_args.args[2]
        self.assertEqual(transform["alignment"], 5)
        self.assertEqual(transform["boundsType"], "OBS_BOUNDS_SCALE_OUTER")
        self.assertEqual(transform["boundsAlignment"], 0)
        self.assertEqual(transform["boundsWidth"], 1280.0)
        self.assertEqual(transform["boundsHeight"], 720.0)

    def test_existing_unmarked_profile_is_rejected_and_restored(self):
        self.client.get_profile_list.return_value = response(
            current_profile_name="User", profiles=["User", "GoExport"]
        )
        self.client.get_persistent_data.return_value = response(slot_value=None)
        backend = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "not owned"):
                backend.prepare(
                    Mock(),
                    Mock(),
                    CaptureArtifacts(root / "v", root / "a", root / "obs"),
                )
        self.client.remove_profile.assert_not_called()
        self.client.set_current_profile.assert_any_call("User")

    def test_force_profile_allows_existing_unmarked_resources(self):
        self.args.obs_force_profile = True
        self.client.get_profile_list.return_value = response(
            current_profile_name="User", profiles=["User", "GoExport"]
        )
        self.client.get_persistent_data.return_value = response(slot_value=None)
        self.client.get_scene_collection_list.return_value = response(
            current_scene_collection_name="User Scenes",
            scene_collections=["User Scenes", "GoExport"],
        )
        backend = self.backend()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend.prepare(
                Mock(),
                Mock(),
                CaptureArtifacts(root / "v", root / "a", root),
            )

        self.client.set_current_profile.assert_any_call("GoExport")
        self.client.set_current_scene_collection.assert_any_call("GoExport")
        self.client.set_persistent_data.assert_called_once()

    def test_unowned_scene_collection_collision_is_rejected(self):
        self.client.get_scene_collection_list.return_value = response(
            current_scene_collection_name="User Scenes",
            scene_collections=["User Scenes", "GoExport"],
        )
        backend = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "cannot be proven"):
                backend.prepare(
                    Mock(),
                    Mock(),
                    CaptureArtifacts(root / "v", root / "a", root / "obs"),
                )
        self.client.set_current_scene_collection.assert_called_once_with("User Scenes")

    def test_stop_returns_exact_owned_recording(self):
        backend = self.backend()
        backend.client = self.client
        backend.recording_started = True
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owned = root / "owned"
            owned.mkdir()
            output = owned / f"goexport-{backend.run_id}.mkv"
            output.write_bytes(b"recording")
            backend.artifacts = CaptureArtifacts(root / "v", root / "a", owned)
            self.client.stop_record.return_value = response(output_path=str(output))
            result = backend.stop()
        self.assertEqual(result.video, output.resolve())
        self.assertTrue(result.audio_is_muxed)
        self.assertEqual(result.owned_paths, (output.resolve(),))

    def test_stop_accepts_obs_reported_name_with_spaces(self):
        backend = self.backend()
        backend.client = self.client
        backend.recording_started = True
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owned = root / "owned workspace"
            owned.mkdir()
            output = owned / "2026-09-22 19-02-54.mkv"
            output.write_bytes(b"recording")
            backend.artifacts = CaptureArtifacts(root / "v", root / "a", owned)
            self.client.stop_record.return_value = response(output_path=str(output))

            result = backend.stop()

        self.assertEqual(result.video, output.resolve())

    def test_stop_waits_for_reported_recording_to_appear(self):
        backend = self.backend()
        backend.client = self.client
        backend.recording_started = True
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owned = root / "owned"
            owned.mkdir()
            output = owned / "delayed recording.mkv"
            backend.artifacts = CaptureArtifacts(root / "v", root / "a", owned)
            self.client.stop_record.return_value = response(output_path=str(output))
            original_is_file = Path.is_file
            checks = 0

            def delayed_is_file(candidate):
                nonlocal checks
                if candidate == output.resolve():
                    checks += 1
                    if checks == 2:
                        output.write_bytes(b"recording")
                return original_is_file(candidate)

            with (
                patch.object(Path, "is_file", delayed_is_file),
                patch.object(obs.time, "sleep") as sleep,
            ):
                result = backend.stop()

        self.assertEqual(result.video, output.resolve())
        sleep.assert_called_once()

    def test_stop_times_out_when_reported_recording_never_appears(self):
        backend = self.backend()
        backend.client = self.client
        backend.recording_started = True
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owned = root / "owned"
            owned.mkdir()
            missing = owned / "missing recording.mkv"
            backend.artifacts = CaptureArtifacts(root / "v", root / "a", owned)
            self.client.stop_record.return_value = response(output_path=str(missing))

            with (
                patch.object(Path, "is_file", return_value=False),
                patch.object(obs.time, "monotonic", side_effect=(0.0, 10.0)),
                self.assertRaisesRegex(RuntimeError, "within 10 seconds"),
            ):
                backend.stop()

        self.assertFalse(backend.recording_started)

    def test_close_restores_scene_collection_then_profile(self):
        backend = self.backend()
        backend.client = self.client
        backend.original_scene_collection = "User Scenes"
        backend.original_profile = "User"
        backend.close()
        calls = self.client.method_calls
        self.assertLess(
            calls.index(call.set_current_scene_collection("User Scenes")),
            calls.index(call.set_current_profile("User")),
        )
        self.client.disconnect.assert_called_once()

    def test_stop_rejects_output_outside_owned_directory(self):
        backend = self.backend()
        backend.client = self.client
        backend.recording_started = True
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend.artifacts = CaptureArtifacts(root / "v", root / "a", root / "owned")
            self.client.stop_record.return_value = response(
                output_path=str(root / "foreign.mkv")
            )
            with self.assertRaisesRegex(RuntimeError, "outside"):
                backend.stop()

    def test_connection_error_never_echoes_password(self):
        factory = Mock(side_effect=RuntimeError("connection failed"))
        backend = OBSBackend(
            self.args, Mock(), Path("ffmpeg"), "title", client_factory=factory
        )
        with patch.dict("os.environ", {"GOEXPORT_OBS_PASSWORD": "sentinel"}):
            with self.assertRaises(RuntimeError) as caught:
                backend._connect()
        self.assertNotIn("sentinel", str(caught.exception))
        self.assertEqual(factory.call_args.kwargs["password"], "sentinel")

    def test_windows_uses_window_capture_with_application_audio(self):
        backend = self.backend()
        with patch.object(obs.config, "SYSTEM", "Windows"):
            kind, settings, audio_kind = backend._source_strategy({"window_capture"})
        self.assertEqual(kind, "window_capture")
        self.assertTrue(settings["capture_audio"])
        self.assertFalse(settings["cursor"])
        self.assertIsNone(audio_kind)

    def test_linux_uses_xcomposite_and_pulseaudio(self):
        backend = self.backend()
        with patch.object(obs.config, "SYSTEM", "Linux"):
            kind, settings, audio_kind = backend._source_strategy(
                {"xcomposite_input", "pulse_output_capture"}
            )
        self.assertEqual(kind, "xcomposite_input")
        self.assertFalse(settings["show_cursor"])
        self.assertEqual(audio_kind, "pulse_output_capture")

    def test_linux_configures_xcomposite_capture_window_property(self):
        backend = self.backend()
        self.client.get_input_kind_list.return_value = response(
            input_kinds=["xcomposite_input", "pulse_output_capture"]
        )
        self.client.get_input_properties_list_property_items.return_value = response(
            property_items=[
                {
                    "itemName": "GoExport Recorder test — Chromium",
                    "itemValue": "0x123456",
                }
            ]
        )
        with (
            patch.object(obs.config, "SYSTEM", "Linux"),
            tempfile.TemporaryDirectory() as directory,
        ):
            root = Path(directory)
            backend.prepare(
                Mock(),
                Mock(),
                CaptureArtifacts(root / "v", root / "a", root / "obs"),
            )

        self.client.get_input_properties_list_property_items.assert_called_once_with(
            "GoExport Chromium Capture", "capture_window"
        )
        video_settings = [
            call.args[1]
            for call in self.client.set_input_settings.call_args_list
            if call.args[0] == "GoExport Chromium Capture"
        ]
        self.assertEqual(video_settings[-1]["capture_window"], "0x123456")
        self.assertNotIn("window", video_settings[-1])

    def test_linux_requires_shared_x11_display(self):
        backend = self.backend()
        with patch.object(obs.config, "SYSTEM", "Linux"):
            with self.assertRaisesRegex(RuntimeError, "X11 DISPLAY"):
                backend.check_available(None)


if __name__ == "__main__":
    unittest.main()
