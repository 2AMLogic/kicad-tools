"""Tests for kicad_tools.mcp.tools.session module.

Tests the complete session management workflow:
start_session -> query_move -> apply_move -> commit/rollback

Also tests thread safety, session expiry, and the SessionManager class.
"""

import dataclasses
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pytest

pytest.importorskip("pydantic")

from kicad_tools.drc.incremental import DRCDelta, Violation
from kicad_tools.mcp.tools import session as session_tools
from kicad_tools.mcp.tools.session import (
    apply_move,
    commit_session,
    get_session_manager,
    query_move,
    reset_session_manager,
    rollback_session,
    session_status,
    start_session,
    undo_move,
)
from kicad_tools.optim.session import PlacementSession
from kicad_tools.schema.pcb import PCB
from tests.test_predictive_drc import PCB_THERMAL

# Simple PCB with movable components for session testing
SESSION_TEST_PCB = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "VCC")
  (net 2 "GND")
  (net 3 "SIG1")
  (net 4 "SIG2")

  (gr_line (start 0 0) (end 100 0) (layer "Edge.Cuts") (stroke (width 0.1)))
  (gr_line (start 100 0) (end 100 80) (layer "Edge.Cuts") (stroke (width 0.1)))
  (gr_line (start 100 80) (end 0 80) (layer "Edge.Cuts") (stroke (width 0.1)))
  (gr_line (start 0 80) (end 0 0) (layer "Edge.Cuts") (stroke (width 0.1)))

  (footprint "R_0603"
    (layer "F.Cu")
    (at 20 20)
    (attr smd)
    (property "Reference" "R1")
    (property "Value" "10k")
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "VCC"))
    (pad "2" smd rect (at 0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 3 "SIG1"))
  )

  (footprint "R_0603"
    (layer "F.Cu")
    (at 40 20)
    (attr smd)
    (property "Reference" "R2")
    (property "Value" "10k")
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 3 "SIG1"))
    (pad "2" smd rect (at 0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 4 "SIG2"))
  )

  (footprint "C_0603"
    (layer "F.Cu")
    (at 30 40)
    (attr smd)
    (property "Reference" "C1")
    (property "Value" "100nF")
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 4 "SIG2"))
    (pad "2" smd rect (at 0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "GND"))
  )

  (footprint "C_0603"
    (layer "F.Cu")
    (at 50 40)
    (attr smd)
    (property "Reference" "C2")
    (property "Value" "100nF")
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "VCC"))
    (pad "2" smd rect (at 0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "GND"))
  )

  (segment (start 20.5 20) (end 39.5 20) (width 0.25) (layer "F.Cu") (net 3))
  (segment (start 40.5 20) (end 29.5 40) (width 0.25) (layer "F.Cu") (net 4))
)
"""


@pytest.fixture(autouse=True)
def reset_sessions():
    """Reset session manager before each test."""
    reset_session_manager()
    yield
    reset_session_manager()


@pytest.fixture
def session_pcb_path(tmp_path: Path) -> str:
    """Create a temporary PCB file for testing."""
    pcb_file = tmp_path / "test_board.kicad_pcb"
    pcb_file.write_text(SESSION_TEST_PCB)
    return str(pcb_file)


class TestStartSession:
    """Tests for start_session function."""

    def test_start_session_success(self, session_pcb_path: str) -> None:
        """Test successful session creation."""
        result = start_session(session_pcb_path)

        assert result.success is True
        assert result.session_id != ""
        assert result.component_count == 4  # R1, R2, C1, C2
        assert result.initial_score > 0
        assert result.error_message is None

    def test_start_session_with_fixed_refs(self, session_pcb_path: str) -> None:
        """Test session with fixed components."""
        result = start_session(session_pcb_path, fixed_refs=["R1", "C1"])

        assert result.success is True
        assert result.fixed_count >= 2

    def test_start_session_file_not_found(self) -> None:
        """Test error handling for missing file."""
        result = start_session("/nonexistent/path/board.kicad_pcb")

        assert result.success is False
        assert "not found" in result.error_message.lower()

    def test_start_session_invalid_extension(self, tmp_path: Path) -> None:
        """Test error handling for invalid file extension."""
        invalid_file = tmp_path / "test.txt"
        invalid_file.write_text("not a pcb")

        result = start_session(str(invalid_file))

        assert result.success is False
        assert "extension" in result.error_message.lower()

    def test_start_session_creates_unique_ids(self, session_pcb_path: str) -> None:
        """Test that each session gets a unique ID."""
        result1 = start_session(session_pcb_path)
        result2 = start_session(session_pcb_path)

        assert result1.session_id != result2.session_id

        # Clean up
        rollback_session(result1.session_id)
        rollback_session(result2.session_id)


class TestQueryMove:
    """Tests for query_move function."""

    def test_query_move_success(self, session_pcb_path: str) -> None:
        """Test successful move query."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = query_move(session_id, "R1", 25.0, 25.0)

        assert result.success is True
        assert result.would_succeed is True
        assert isinstance(result.score_delta, float)
        assert result.error_message is None

        rollback_session(session_id)

    def test_query_move_does_not_change_state(self, session_pcb_path: str) -> None:
        """Test that query doesn't modify session state."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id
        manager = get_session_manager()
        metadata = manager.get(session_id)

        # Query a move
        query_move(session_id, "R1", 25.0, 25.0)

        # Verify no pending moves
        assert len(metadata.session.pending_moves) == 0

        rollback_session(session_id)

    def test_query_move_invalid_session(self) -> None:
        """Test error handling for invalid session."""
        result = query_move("invalid-session-id", "R1", 25.0, 25.0)

        assert result.success is False
        assert "not found" in result.error_message.lower()

    def test_query_move_invalid_component(self, session_pcb_path: str) -> None:
        """Test error handling for invalid component."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = query_move(session_id, "INVALID", 25.0, 25.0)

        assert result.success is False
        assert "not found" in result.error_message.lower()

        rollback_session(session_id)

    def test_query_move_with_rotation(self, session_pcb_path: str) -> None:
        """Test move query with rotation."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = query_move(session_id, "R1", 25.0, 25.0, rotation=90.0)

        assert result.success is True

        rollback_session(session_id)


class TestApplyMove:
    """Tests for apply_move function."""

    def test_apply_move_success(self, session_pcb_path: str) -> None:
        """Test successful move application."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = apply_move(session_id, "R1", 25.0, 25.0)

        assert result.success is True
        assert result.move_id > 0
        assert result.pending_moves == 1
        assert result.component is not None
        assert result.component.x == 25.0
        assert result.component.y == 25.0

        rollback_session(session_id)

    def test_apply_move_updates_pending_count(self, session_pcb_path: str) -> None:
        """Test that pending moves count increases."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result1 = apply_move(session_id, "R1", 25.0, 25.0)
        assert result1.pending_moves == 1

        result2 = apply_move(session_id, "R2", 45.0, 25.0)
        assert result2.pending_moves == 2

        rollback_session(session_id)

    def test_apply_move_with_rotation(self, session_pcb_path: str) -> None:
        """Test move with rotation."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = apply_move(session_id, "R1", 25.0, 25.0, rotation=90.0)

        assert result.success is True
        assert result.component.rotation == 90.0

        rollback_session(session_id)

    def test_apply_move_invalid_session(self) -> None:
        """Test error handling for invalid session."""
        result = apply_move("invalid-session-id", "R1", 25.0, 25.0)

        assert result.success is False
        assert "not found" in result.error_message.lower()


class TestUndoMove:
    """Tests for undo_move function."""

    def test_undo_move_success(self, session_pcb_path: str) -> None:
        """Test successful undo."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        # Apply a move
        apply_move(session_id, "R1", 25.0, 25.0)

        # Undo it
        result = undo_move(session_id)

        assert result.success is True
        assert result.pending_moves == 0
        assert result.restored_component is not None
        assert result.restored_component.x == 20.0  # Original position
        assert result.restored_component.y == 20.0

        rollback_session(session_id)

    def test_undo_move_multiple(self, session_pcb_path: str) -> None:
        """Test undoing multiple moves."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        # Apply two moves
        apply_move(session_id, "R1", 25.0, 25.0)
        apply_move(session_id, "R1", 30.0, 30.0)

        # Undo once
        result1 = undo_move(session_id)
        assert result1.pending_moves == 1
        assert result1.restored_component.x == 25.0

        # Undo again
        result2 = undo_move(session_id)
        assert result2.pending_moves == 0
        assert result2.restored_component.x == 20.0

        rollback_session(session_id)

    def test_undo_move_no_moves(self, session_pcb_path: str) -> None:
        """Test undo when no moves to undo."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = undo_move(session_id)

        assert result.success is False
        assert "no moves" in result.error_message.lower()

        rollback_session(session_id)

    def test_undo_move_invalid_session(self) -> None:
        """Test error handling for invalid session."""
        result = undo_move("invalid-session-id")

        assert result.success is False
        assert "not found" in result.error_message.lower()


class TestCommitSession:
    """Tests for commit_session function."""

    def test_commit_session_success(self, session_pcb_path: str, tmp_path: Path) -> None:
        """Test successful commit."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        # Apply a move
        apply_move(session_id, "R1", 25.0, 25.0)

        # Commit to a different file
        output_path = str(tmp_path / "output.kicad_pcb")
        result = commit_session(session_id, output_path)

        assert result.success is True
        assert result.output_path == output_path
        assert result.moves_applied == 1
        assert result.session_closed is True
        assert "R1" in result.components_moved

        # Verify the file was saved
        assert Path(output_path).exists()

        # Verify the position was updated in the file
        pcb = PCB.load(output_path)
        r1 = next(fp for fp in pcb.footprints if fp.reference == "R1")
        assert r1.position[0] == 25.0
        assert r1.position[1] == 25.0

    def test_commit_session_overwrites_original(self, tmp_path: Path) -> None:
        """Test commit without output_path overwrites original."""
        # Create a temp PCB file
        pcb_file = tmp_path / "test_board.kicad_pcb"
        pcb_file.write_text(SESSION_TEST_PCB)
        pcb_path = str(pcb_file)

        session_result = start_session(pcb_path)
        session_id = session_result.session_id

        # Apply a move
        apply_move(session_id, "R1", 25.0, 25.0)

        # Commit without output_path
        result = commit_session(session_id)

        assert result.success is True
        assert result.output_path == pcb_path

        # Verify the original file was updated
        pcb = PCB.load(pcb_path)
        r1 = next(fp for fp in pcb.footprints if fp.reference == "R1")
        assert r1.position[0] == 25.0

    def test_commit_session_closes_session(self, session_pcb_path: str, tmp_path: Path) -> None:
        """Test that commit closes the session."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        apply_move(session_id, "R1", 25.0, 25.0)

        output_path = str(tmp_path / "output.kicad_pcb")
        commit_session(session_id, output_path)

        # Session should no longer exist
        manager = get_session_manager()
        assert manager.get(session_id) is None

    def test_commit_session_reports_score_improvement(
        self, session_pcb_path: str, tmp_path: Path
    ) -> None:
        """Test that commit reports score improvement."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id
        initial_score = session_result.initial_score

        apply_move(session_id, "R1", 25.0, 25.0)

        output_path = str(tmp_path / "output.kicad_pcb")
        result = commit_session(session_id, output_path)

        assert result.initial_score == pytest.approx(initial_score, rel=0.01)
        # Score improvement is initial - final (positive = improvement)
        assert isinstance(result.score_improvement, float)

    def test_commit_session_invalid_session(self) -> None:
        """Test error handling for invalid session."""
        result = commit_session("invalid-session-id")

        assert result.success is False
        assert "not found" in result.error_message.lower()


class TestRollbackSession:
    """Tests for rollback_session function."""

    def test_rollback_session_success(self, session_pcb_path: str) -> None:
        """Test successful rollback."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        # Apply some moves
        apply_move(session_id, "R1", 25.0, 25.0)
        apply_move(session_id, "R2", 45.0, 25.0)

        result = rollback_session(session_id)

        assert result.success is True
        assert result.moves_discarded == 2
        assert result.session_closed is True

    def test_rollback_session_closes_session(self, session_pcb_path: str) -> None:
        """Test that rollback closes the session."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        rollback_session(session_id)

        manager = get_session_manager()
        assert manager.get(session_id) is None

    def test_rollback_session_no_moves(self, session_pcb_path: str) -> None:
        """Test rollback with no pending moves."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = rollback_session(session_id)

        assert result.success is True
        assert result.moves_discarded == 0
        assert result.session_closed is True

    def test_rollback_session_invalid_session(self) -> None:
        """Test error handling for invalid session."""
        result = rollback_session("invalid-session-id")

        assert result.success is False
        assert "not found" in result.error_message.lower()


class TestFullWorkflow:
    """End-to-end tests for the complete session workflow."""

    def test_full_workflow_query_apply_commit(self, session_pcb_path: str, tmp_path: Path) -> None:
        """Test: start -> query -> apply -> commit."""
        # Start session
        start_result = start_session(session_pcb_path)
        assert start_result.success
        session_id = start_result.session_id

        # Query a move first
        query_result = query_move(session_id, "C1", 35.0, 35.0)
        assert query_result.success
        assert query_result.would_succeed

        # Apply the move
        apply_result = apply_move(session_id, "C1", 35.0, 35.0)
        assert apply_result.success
        assert apply_result.pending_moves == 1

        # Commit changes
        output_path = str(tmp_path / "output.kicad_pcb")
        commit_result = commit_session(session_id, output_path)
        assert commit_result.success
        assert commit_result.moves_applied == 1
        assert "C1" in commit_result.components_moved

        # Verify file was updated
        pcb = PCB.load(output_path)
        c1 = next(fp for fp in pcb.footprints if fp.reference == "C1")
        assert c1.position[0] == 35.0
        assert c1.position[1] == 35.0

    def test_full_workflow_apply_undo_commit(self, session_pcb_path: str, tmp_path: Path) -> None:
        """Test: start -> apply -> undo -> apply -> commit."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        # Apply move
        apply_move(session_id, "R1", 25.0, 25.0)
        assert get_session_manager().get(session_id).session.pending_moves

        # Undo
        undo_result = undo_move(session_id)
        assert undo_result.success
        assert undo_result.pending_moves == 0

        # Apply different move
        apply_move(session_id, "R2", 50.0, 25.0)

        # Commit
        output_path = str(tmp_path / "output.kicad_pcb")
        commit_result = commit_session(session_id, output_path)
        assert commit_result.moves_applied == 1
        assert "R2" in commit_result.components_moved

        # Verify only R2 was moved
        pcb = PCB.load(output_path)
        r1 = next(fp for fp in pcb.footprints if fp.reference == "R1")
        r2 = next(fp for fp in pcb.footprints if fp.reference == "R2")
        assert r1.position[0] == 20.0  # Original position
        assert r2.position[0] == 50.0  # New position

    def test_full_workflow_apply_rollback(self, session_pcb_path: str) -> None:
        """Test: start -> apply -> rollback (no file changes)."""
        # Get original positions
        original_pcb = PCB.load(session_pcb_path)
        original_r1 = next(fp for fp in original_pcb.footprints if fp.reference == "R1")
        original_pos = original_r1.position

        # Start session and apply moves
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        apply_move(session_id, "R1", 50.0, 50.0)
        apply_move(session_id, "R2", 60.0, 60.0)

        # Rollback
        rollback_result = rollback_session(session_id)
        assert rollback_result.success
        assert rollback_result.moves_discarded == 2

        # Verify original file was not modified
        reloaded_pcb = PCB.load(session_pcb_path)
        reloaded_r1 = next(fp for fp in reloaded_pcb.footprints if fp.reference == "R1")
        assert reloaded_r1.position[0] == original_pos[0]
        assert reloaded_r1.position[1] == original_pos[1]

    def test_multiple_components_workflow(self, session_pcb_path: str, tmp_path: Path) -> None:
        """Test moving multiple components in one session."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        # Move multiple components
        apply_move(session_id, "R1", 25.0, 25.0)
        apply_move(session_id, "R2", 45.0, 25.0)
        apply_move(session_id, "C1", 35.0, 45.0)

        # Query a fourth component
        query_result = query_move(session_id, "C2", 55.0, 45.0)
        assert query_result.success

        # Apply it
        apply_move(session_id, "C2", 55.0, 45.0)

        # Commit
        output_path = str(tmp_path / "output.kicad_pcb")
        commit_result = commit_session(session_id, output_path)

        assert commit_result.moves_applied == 4
        assert len(commit_result.components_moved) == 4


class TestResultSerialization:
    """Tests for result type serialization."""

    def test_start_session_result_to_dict(self, session_pcb_path: str) -> None:
        """Test StartSessionResult serialization."""
        result = start_session(session_pcb_path)
        d = result.to_dict()

        assert "success" in d
        assert "session_id" in d
        assert "component_count" in d
        assert "initial_score" in d

        rollback_session(result.session_id)

    def test_query_move_result_to_dict(self, session_pcb_path: str) -> None:
        """Test QueryMoveResult serialization."""
        session_result = start_session(session_pcb_path)
        result = query_move(session_result.session_id, "R1", 25.0, 25.0)
        d = result.to_dict()

        assert "success" in d
        assert "would_succeed" in d
        assert "score_delta" in d
        assert "new_violations" in d
        assert "routing_impact" in d

        rollback_session(session_result.session_id)

    def test_apply_move_result_to_dict(self, session_pcb_path: str) -> None:
        """Test ApplyMoveResult serialization."""
        session_result = start_session(session_pcb_path)
        result = apply_move(session_result.session_id, "R1", 25.0, 25.0)
        d = result.to_dict()

        assert "success" in d
        assert "move_id" in d
        assert "component" in d
        assert "pending_moves" in d

        rollback_session(session_result.session_id)

    def test_commit_result_to_dict(self, session_pcb_path: str, tmp_path: Path) -> None:
        """Test CommitResult serialization."""
        session_result = start_session(session_pcb_path)
        apply_move(session_result.session_id, "R1", 25.0, 25.0)

        output_path = str(tmp_path / "output.kicad_pcb")
        result = commit_session(session_result.session_id, output_path)
        d = result.to_dict()

        assert "success" in d
        assert "output_path" in d
        assert "moves_applied" in d
        assert "score_improvement" in d
        assert "components_moved" in d

    def test_rollback_result_to_dict(self, session_pcb_path: str) -> None:
        """Test RollbackResult serialization."""
        session_result = start_session(session_pcb_path)
        result = rollback_session(session_result.session_id)
        d = result.to_dict()

        assert "success" in d
        assert "moves_discarded" in d
        assert "session_closed" in d

    def test_undo_result_to_dict(self, session_pcb_path: str) -> None:
        """Test UndoResult serialization."""
        session_result = start_session(session_pcb_path)
        apply_move(session_result.session_id, "R1", 25.0, 25.0)
        result = undo_move(session_result.session_id)
        d = result.to_dict()

        assert "success" in d
        assert "restored_component" in d
        assert "pending_moves" in d
        assert "current_score" in d

        rollback_session(session_result.session_id)


class TestDRCDeltaInQueryMove:
    """Tests for DRC delta preview in query_move responses (issue #518)."""

    def test_query_move_includes_drc_preview(self, session_pcb_path: str) -> None:
        """Test that query_move response includes drc_preview field."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = query_move(session_id, "R1", 25.0, 25.0)

        assert result.success is True
        # DRC preview should be present
        assert hasattr(result, "drc_preview")
        assert hasattr(result, "net_drc_change")
        assert hasattr(result, "recommendation")

        rollback_session(session_id)

    def test_query_move_drc_preview_structure(self, session_pcb_path: str) -> None:
        """Test DRC preview has expected structure."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = query_move(session_id, "R1", 25.0, 25.0)

        # If DRC preview is present, check its structure
        if result.drc_preview:
            d = result.drc_preview.to_dict()
            assert "new_violations" in d
            assert "resolved_violations" in d
            assert "total_violations" in d
            assert "delta" in d
            assert "check_time_ms" in d

        rollback_session(session_id)

    def test_query_move_recommendation_present(self, session_pcb_path: str) -> None:
        """Test that recommendation field provides actionable guidance."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = query_move(session_id, "R1", 25.0, 25.0)

        # Recommendation should be non-empty
        assert isinstance(result.recommendation, str)
        # Should contain keywords like RECOMMEND, CAUTION, or NEUTRAL
        assert any(
            keyword in result.recommendation for keyword in ["RECOMMEND", "CAUTION", "NEUTRAL"]
        )

        rollback_session(session_id)

    def test_query_move_serialization_includes_drc(self, session_pcb_path: str) -> None:
        """Test QueryMoveResult serialization includes DRC fields."""
        session_result = start_session(session_pcb_path)
        result = query_move(session_result.session_id, "R1", 25.0, 25.0)
        d = result.to_dict()

        assert "drc_preview" in d
        assert "net_drc_change" in d
        assert "recommendation" in d

        rollback_session(session_result.session_id)


class TestDRCDeltaInApplyMove:
    """Tests for DRC delta in apply_move responses (issue #518)."""

    def test_apply_move_includes_drc_delta(self, session_pcb_path: str) -> None:
        """Test that apply_move response includes drc field."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = apply_move(session_id, "R1", 25.0, 25.0)

        assert result.success is True
        assert hasattr(result, "drc")

        rollback_session(session_id)

    def test_apply_move_drc_structure(self, session_pcb_path: str) -> None:
        """Test DRC delta has expected structure."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = apply_move(session_id, "R1", 25.0, 25.0)

        # If DRC is present, check its structure
        if result.drc:
            d = result.drc.to_dict()
            assert "new_violations" in d
            assert "resolved_violations" in d
            assert "total_violations" in d
            assert "delta" in d
            assert "check_time_ms" in d

        rollback_session(session_id)

    def test_apply_move_serialization_includes_drc(self, session_pcb_path: str) -> None:
        """Test ApplyMoveResult serialization includes DRC field."""
        session_result = start_session(session_pcb_path)
        result = apply_move(session_result.session_id, "R1", 25.0, 25.0)
        d = result.to_dict()

        assert "drc" in d

        rollback_session(session_result.session_id)


class TestDRCDeltaWithViolations:
    """Issue #11142: a move whose DRCDelta is non-empty returns the delta instead of raising."""

    @pytest.fixture
    def thermal_pcb_path(self, tmp_path: Path) -> str:
        pcb_file = tmp_path / "thermal_board.kicad_pcb"
        pcb_file.write_text(PCB_THERMAL)
        return str(pcb_file)

    def test_apply_move_creating_violation_returns_drc_delta(self, thermal_pcb_path: str) -> None:
        """R1 onto R2 (different nets touching) reports the new clearance violation."""
        session_id = start_session(thermal_pcb_path).session_id

        result = apply_move(session_id, "R1", 25.0, 20.0)

        assert result.success is True
        assert result.drc is not None
        assert len(result.drc.new_violations) == 1
        assert result.drc.resolved_violations == []
        assert result.drc.delta == "+1 -0 = +1 net"

        detail = result.drc.new_violations[0]
        assert detail.id
        assert detail.type == "clearance"
        assert detail.severity == "error"
        assert "Clearance" in detail.message
        assert sorted(detail.components) == ["R1-1", "R2-1"]
        assert detail.location == pytest.approx((24.49, 20.0), abs=1e-6, rel=0)

        rollback_session(session_id)

    def test_query_move_creating_violation_returns_drc_preview(self, thermal_pcb_path: str) -> None:
        """Previewing the same move returns a non-empty drc_preview without raising."""
        session_id = start_session(thermal_pcb_path).session_id

        result = query_move(session_id, "R1", 25.0, 20.0)

        assert result.success is True
        assert result.would_succeed is True
        assert result.drc_preview is not None
        assert len(result.drc_preview.new_violations) == 1
        assert result.drc_preview.resolved_violations == []
        assert result.net_drc_change == 1
        assert result.recommendation.startswith("CAUTION")

        rollback_session(session_id)

    def test_move_resolving_violation_populates_resolved_with_same_id(
        self, thermal_pcb_path: str
    ) -> None:
        """Moving R1 back resolves the violation under the id it was created with."""
        session_id = start_session(thermal_pcb_path).session_id

        created = apply_move(session_id, "R1", 25.0, 20.0)
        resolved = apply_move(session_id, "R1", 20.0, 20.0)

        assert resolved.success is True
        assert resolved.drc is not None
        assert resolved.drc.new_violations == []
        assert len(resolved.drc.resolved_violations) == 1
        assert resolved.drc.delta == "+0 -1 = -1 net"

        before = created.drc.new_violations[0]
        after = resolved.drc.resolved_violations[0]
        assert after.id == before.id
        assert after.type == before.type
        assert after.components == before.components
        assert after.location == before.location

        rollback_session(session_id)

    def test_drc_neutral_move_returns_empty_delta_lists(self, thermal_pcb_path: str) -> None:
        """A DRC-neutral move still returns a delta with empty lists."""
        session_id = start_session(thermal_pcb_path).session_id

        result = apply_move(session_id, "U2", 75.0, 90.0)

        assert result.success is True
        assert result.drc is not None
        assert result.drc.new_violations == []
        assert result.drc.resolved_violations == []
        assert result.drc.delta == "+0 -0 = +0 net"

        rollback_session(session_id)

    def test_convert_drc_delta_none_returns_none(self) -> None:
        """A missing delta converts to None."""
        assert session_tools._convert_drc_delta(None) is None

    def test_convert_drc_delta_maps_fields_and_derives_stable_id(self) -> None:
        """Fields map across, a falsy severity falls back to "error", and the id is deterministic."""
        violation = Violation(
            rule_id="clearance",
            message="Clearance 0.050mm < minimum 0.102mm",
            severity="",
            location=(1.0, 2.5),
            items=("C1-1", "R3-2"),
        )
        same_identity = Violation(
            rule_id="clearance",
            message="unrelated wording",
            severity="warning",
            location=(1.0, 2.5),
            items=("C1-1", "R3-2"),
        )

        created = session_tools._convert_drc_delta(DRCDelta(new_violations=[violation]))
        resolved = session_tools._convert_drc_delta(DRCDelta(resolved_violations=[same_identity]))

        assert created is not None and resolved is not None
        detail = created.new_violations[0]
        assert detail.id == resolved.resolved_violations[0].id
        assert detail.id.startswith("clearance")
        assert all(component in detail.id for component in ("C1-1", "R3-2"))
        assert detail.type == "clearance"
        assert detail.severity == "error"
        assert resolved.resolved_violations[0].severity == "warning"
        assert detail.message == violation.message
        assert detail.components == ["C1-1", "R3-2"]
        assert detail.location == (1.0, 2.5)

        other_rule = Violation(
            rule_id="short", message="m", location=(1.0, 2.5), items=("C1-1", "R3-2")
        )
        other = session_tools._convert_drc_delta(DRCDelta(new_violations=[other_rule]))
        assert other is not None
        assert other.new_violations[0].id != detail.id


class TestSessionStatus:
    """Tests for session_status function with DRC summary (issue #518)."""

    def test_session_status_success(self, session_pcb_path: str) -> None:
        """Test successful session status query."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = session_status(session_id)

        assert result.success is True
        assert result.session_id == session_id
        assert result.error_message is None

        rollback_session(session_id)

    def test_session_status_includes_drc_summary(self, session_pcb_path: str) -> None:
        """Test that session status includes DRC summary."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = session_status(session_id)

        assert result.drc_summary is not None
        assert hasattr(result.drc_summary, "total_violations")
        assert hasattr(result.drc_summary, "by_severity")
        assert hasattr(result.drc_summary, "by_type")
        assert hasattr(result.drc_summary, "trend")
        assert hasattr(result.drc_summary, "session_delta")

        rollback_session(session_id)

    def test_session_status_drc_summary_structure(self, session_pcb_path: str) -> None:
        """Test DRC summary has expected structure."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = session_status(session_id)
        d = result.drc_summary.to_dict()

        assert "total_violations" in d
        assert "by_severity" in d
        assert "by_type" in d
        assert "trend" in d
        assert "session_delta" in d
        assert isinstance(d["by_severity"], dict)
        assert isinstance(d["by_type"], dict)

        rollback_session(session_id)

    def test_session_status_invalid_session(self) -> None:
        """Test error handling for invalid session."""
        result = session_status("invalid-session-id")

        assert result.success is False
        assert "not found" in result.error_message.lower()

    def test_session_status_updates_after_move(self, session_pcb_path: str) -> None:
        """Test that session status updates after applying moves."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        # Get initial status
        status1 = session_status(session_id)
        initial_score = status1.current_score

        # Apply a move
        apply_move(session_id, "R1", 25.0, 25.0)

        # Get updated status
        status2 = session_status(session_id)

        assert status2.pending_moves == 1
        # Score should have changed (may be better or worse)
        assert status2.current_score != initial_score or status2.score_delta != 0

        rollback_session(session_id)

    def test_session_status_serialization(self, session_pcb_path: str) -> None:
        """Test SessionStatusResult serialization."""
        session_result = start_session(session_pcb_path)
        result = session_status(session_result.session_id)
        d = result.to_dict()

        assert "success" in d
        assert "session_id" in d
        assert "pending_moves" in d
        assert "current_score" in d
        assert "initial_score" in d
        assert "score_delta" in d
        assert "drc_summary" in d

        rollback_session(session_result.session_id)


class TestDRCDeltaWorkflow:
    """End-to-end tests for DRC delta workflow (issue #518)."""

    def test_drc_delta_workflow_query_then_apply(self, session_pcb_path: str) -> None:
        """Test that DRC info is consistent between query and apply."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        # Query first
        query_result = query_move(session_id, "R1", 25.0, 25.0)
        query_net_change = query_result.net_drc_change

        # Apply same move
        apply_result = apply_move(session_id, "R1", 25.0, 25.0)

        # DRC info should be present in both
        assert query_result.drc_preview is not None or apply_result.drc is not None

        # If both have DRC info, net change direction should match
        if query_result.drc_preview and apply_result.drc:
            apply_net_change = len(apply_result.drc.new_violations) - len(
                apply_result.drc.resolved_violations
            )
            # Direction should be same (both positive, both negative, or both zero)
            if query_net_change != 0:
                assert (query_net_change > 0) == (apply_net_change > 0) or apply_net_change == 0

        rollback_session(session_id)

    def test_drc_delta_response_time(self, session_pcb_path: str) -> None:
        """Test that DRC check time is reported and reasonable (<20ms target)."""
        session_result = start_session(session_pcb_path)
        session_id = session_result.session_id

        result = query_move(session_id, "R1", 25.0, 25.0)

        if result.drc_preview:
            # Check time should be reported
            assert result.drc_preview.check_time_ms >= 0
            # For this simple board, should be well under 20ms
            # (using 100ms as a generous upper bound for test reliability)
            assert result.drc_preview.check_time_ms < 100

        rollback_session(session_id)


class TestSessionManagerThreadSafety:
    """Tests for thread-safe concurrent access to SessionManager."""

    def test_concurrent_create(self, session_pcb_path: str) -> None:
        """Test that concurrent session creation produces unique IDs."""
        manager = get_session_manager()
        num_threads = 10
        session_ids: list[str] = []

        def create_session():
            result = start_session(session_pcb_path)
            return result.session_id

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(create_session) for _ in range(num_threads)]
            for future in as_completed(futures):
                session_ids.append(future.result())

        # All sessions should be created with unique IDs
        assert len(session_ids) == num_threads
        assert len(set(session_ids)) == num_threads
        assert len(manager) == num_threads

        # Clean up
        for sid in session_ids:
            rollback_session(sid)

    def test_concurrent_get(self, session_pcb_path: str) -> None:
        """Test that concurrent session access works correctly."""
        result = start_session(session_pcb_path)
        session_id = result.session_id
        manager = get_session_manager()
        num_threads = 10
        results: list[bool] = []

        def get_session():
            metadata = manager.get(session_id)
            return metadata is not None

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(get_session) for _ in range(num_threads)]
            for future in as_completed(futures):
                results.append(future.result())

        assert all(results)
        assert len(results) == num_threads

        rollback_session(session_id)

    def test_concurrent_access_with_queries(self, session_pcb_path: str) -> None:
        """Test that concurrent query_move operations don't interfere."""
        result = start_session(session_pcb_path)
        session_id = result.session_id
        num_threads = 5
        errors: list[Exception] = []

        def query_session(x_offset: float):
            try:
                query_move(session_id, "R1", 20.0 + x_offset, 20.0)
            except Exception as e:
                errors.append(e)

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(query_session, float(i)) for i in range(num_threads)]
            for future in as_completed(futures):
                future.result()

        assert len(errors) == 0

        rollback_session(session_id)

    def test_concurrent_query_move_results_match_sequential(self, session_pcb_path: str) -> None:
        """Concurrent query_move calls to different targets each return what the same query
        returns when run alone, and leave every component where it was (#11072)."""
        num_threads = 5
        targets = [(20.0 + i, 20.0 + 2.0 * i) for i in range(num_threads)]

        def signature(result) -> dict:
            data = dataclasses.asdict(result)
            if data["drc_preview"] is not None:
                data["drc_preview"]["check_time_ms"] = 0
            return data

        # Each query alone on its own fresh session is the expected answer.
        expected = []
        for x, y in targets:
            baseline_id = start_session(session_pcb_path).session_id
            expected.append(signature(query_move(baseline_id, "R1", x, y)))
            rollback_session(baseline_id)

        session_id = start_session(session_pcb_path).session_id
        session = get_session_manager().get(session_id).session
        positions_before = {c.ref: (c.x, c.y, c.rotation) for c in session._optimizer.components}

        start_together = threading.Barrier(num_threads)
        results: dict[int, dict] = {}

        def run_query(i: int) -> None:
            start_together.wait(timeout=10)
            results[i] = signature(query_move(session_id, "R1", *targets[i]))

        # A tiny switch interval makes the interpreter hand the GIL over inside
        # query_move rather than after it returns, which is what exposes the race.
        switch_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            with ThreadPoolExecutor(max_workers=num_threads) as executor:
                futures = [executor.submit(run_query, i) for i in range(num_threads)]
                for future in as_completed(futures):
                    future.result()
        finally:
            sys.setswitchinterval(switch_interval)

        assert [results[i] for i in range(num_threads)] == expected
        positions_after = {c.ref: (c.x, c.y, c.rotation) for c in session._optimizer.components}
        assert positions_after == positions_before

        rollback_session(session_id)


class TestSessionLockHeldAcrossPredictions:
    """Issue #11108: query_move / apply_move hold the session lock through their predictions."""

    @pytest.fixture
    def thermal_pcb_path(self, tmp_path: Path) -> str:
        pcb_file = tmp_path / "thermal_board.kicad_pcb"
        pcb_file.write_text(PCB_THERMAL)
        return str(pcb_file)

    @pytest.mark.parametrize(
        ("parked_call", "other_call"),
        [
            pytest.param("query_move", "apply_move", id="query-then-apply"),
            pytest.param("query_move", "query_move", id="query-then-query"),
            pytest.param("apply_move", "apply_move", id="apply-then-apply"),
            pytest.param("apply_move", "undo_move", id="apply-then-undo"),
            pytest.param("apply_move", "query_move", id="apply-then-query"),
        ],
    )
    def test_no_call_lands_between_operation_and_predictions(
        self,
        thermal_pcb_path: str,
        monkeypatch: pytest.MonkeyPatch,
        parked_call: str,
        other_call: str,
    ) -> None:
        session_id = start_session(thermal_pcb_path).session_id
        in_flight = threading.Event()
        release = threading.Event()
        real_get_predictions = session_tools._get_predictions

        def gated_get_predictions(metadata, ref, new_pos):
            if threading.current_thread().name == "held":
                in_flight.set()
                release.wait(timeout=10)
            return real_get_predictions(metadata, ref, new_pos)

        monkeypatch.setattr(session_tools, "_get_predictions", gated_get_predictions)

        def parked():
            if parked_call == "query_move":
                return query_move(session_id, "U2", 75.0, 90.0)
            return apply_move(session_id, "U2", 75.0, 90.0)

        def competing():
            if other_call == "query_move":
                return query_move(session_id, "U3", 10.0, 50.0)
            if other_call == "apply_move":
                return apply_move(session_id, "U3", 10.0, 50.0)
            return undo_move(session_id)

        outcomes: dict[str, object] = {}
        errors: list[BaseException] = []

        def run(name: str, fn) -> None:
            try:
                outcomes[name] = fn()
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        held = threading.Thread(target=run, args=("held", parked), name="held")
        other = threading.Thread(target=run, args=("other", competing), name="other")
        held.start()
        try:
            assert in_flight.wait(timeout=10)
            other.start()
            other.join(timeout=0.25)
            assert other.is_alive()
        finally:
            release.set()
            held.join(timeout=10)
            other.join(timeout=10)

        assert errors == []
        assert "other" in outcomes
        held_result = outcomes["held"]
        assert held_result.success
        if parked_call == "query_move":
            assert [p.type for p in held_result.predictions] == ["thermal"]
        else:
            assert (held_result.move_id, held_result.pending_moves) == (1, 1)

        rollback_session(session_id)


def _park_held_thread_inside(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    in_flight: threading.Event,
    release: threading.Event,
) -> None:
    """Gate ``PlacementSession.<method>`` so the thread named "held" parks before it runs.

    The held thread is parked after the calling MCP tool took its pre-read and
    before its operation, which is the window issue #11130 describes.
    """
    real = getattr(PlacementSession, method)

    def gated(self, *args, **kwargs):
        if threading.current_thread().name == "held":
            in_flight.set()
            release.wait(timeout=10)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(PlacementSession, method, gated)


def _run_with_held_call(held, other, in_flight: threading.Event, release: threading.Event):
    """Park ``held`` in its gate, give ``other`` 250 ms to land, then release.

    Returns ``(outcomes, other_blocked, errors)``; ``other_blocked`` is True when
    ``other`` could not complete while ``held`` was parked.
    """
    outcomes: dict[str, object] = {}
    errors: list[BaseException] = []

    def run(name: str, fn) -> None:
        try:
            outcomes[name] = fn()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    held_thread = threading.Thread(target=run, args=("held", held), name="held")
    other_thread = threading.Thread(target=run, args=("other", other), name="other")
    held_thread.start()
    try:
        assert in_flight.wait(timeout=10)
        other_thread.start()
        other_thread.join(timeout=0.25)
        other_blocked = other_thread.is_alive()
    finally:
        release.set()
        held_thread.join(timeout=10)
        other_thread.join(timeout=10)
    return outcomes, other_blocked, errors


def _lock_is_free(session: PlacementSession) -> bool:
    """True when another thread can take the session lock within 2 s."""
    acquired = threading.Event()

    def probe() -> None:
        if session._lock.acquire(timeout=2):
            acquired.set()
            session._lock.release()

    probe_thread = threading.Thread(target=probe)
    probe_thread.start()
    probe_thread.join(timeout=5)
    return acquired.is_set()


class TestSessionLockHeldAcrossSessionTools:
    """Issue #11130: undo_move / commit_session / rollback_session / session_status read session state under the lock."""

    @pytest.fixture
    def thermal_pcb_path(self, tmp_path: Path) -> str:
        pcb_file = tmp_path / "thermal_board.kicad_pcb"
        pcb_file.write_text(PCB_THERMAL)
        return str(pcb_file)

    def test_undo_move_reports_the_move_it_actually_undid(
        self, thermal_pcb_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_id = start_session(thermal_pcb_path).session_id
        session = get_session_manager().get(session_id).session
        original_u2 = session.get_component_position("U2")
        apply_move(session_id, "U2", 75.0, 90.0)
        in_flight = threading.Event()
        release = threading.Event()
        _park_held_thread_inside(monkeypatch, "undo", in_flight, release)

        outcomes, other_blocked, errors = _run_with_held_call(
            held=lambda: undo_move(session_id),
            other=lambda: apply_move(session_id, "U3", 10.0, 50.0),
            in_flight=in_flight,
            release=release,
        )

        assert errors == []
        held = outcomes["held"]
        assert held.success
        assert (held.restored_component.x, held.restored_component.y) == (
            original_u2["x"],
            original_u2["y"],
        )
        assert held.pending_moves == 0
        assert other_blocked, (
            "a competing call landed between the pending_moves[-1] read and undo()"
        )
        rollback_session(session_id)

    def test_commit_session_lists_every_component_written_to_disk(
        self, thermal_pcb_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_id = start_session(thermal_pcb_path).session_id
        apply_move(session_id, "U2", 75.0, 90.0)
        output_path = str(tmp_path / "committed.kicad_pcb")
        in_flight = threading.Event()
        release = threading.Event()
        _park_held_thread_inside(monkeypatch, "commit", in_flight, release)

        outcomes, other_blocked, errors = _run_with_held_call(
            held=lambda: commit_session(session_id, output_path),
            other=lambda: apply_move(session_id, "U3", 10.0, 50.0),
            in_flight=in_flight,
            release=release,
        )

        assert errors == []
        held = outcomes["held"]
        assert held.success
        assert held.components_moved == ["U2"]
        before = {fp.reference: fp.position for fp in PCB.load(thermal_pcb_path).footprints}
        after = {fp.reference: fp.position for fp in PCB.load(output_path).footprints}
        assert after["U2"] != before["U2"]
        assert after["U3"] == before["U3"], (
            "commit wrote a move that components_moved does not list"
        )
        assert other_blocked, (
            "a competing call landed between the components_moved read and commit()"
        )

    def test_rollback_session_counts_every_move_it_discards(
        self, thermal_pcb_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_id = start_session(thermal_pcb_path).session_id
        session = get_session_manager().get(session_id).session
        apply_move(session_id, "U2", 75.0, 90.0)
        in_flight = threading.Event()
        release = threading.Event()
        _park_held_thread_inside(monkeypatch, "rollback", in_flight, release)

        outcomes, other_blocked, errors = _run_with_held_call(
            held=lambda: rollback_session(session_id),
            other=lambda: apply_move(session_id, "U3", 10.0, 50.0),
            in_flight=in_flight,
            release=release,
        )

        assert errors == []
        assert outcomes["other"].success
        held = outcomes["held"]
        assert held.success
        still_pending = session.get_status()["pending_moves"]
        assert held.moves_discarded + still_pending == 2, (
            "the rollback discarded a move it did not count"
        )
        assert other_blocked, "a competing call landed between the moves_count read and rollback()"

    def test_session_status_reads_both_halves_from_one_instant(
        self, thermal_pcb_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The setup move goes through PlacementSession directly: it creates real DRC
        violations (R1 on top of R2), and the MCP apply_move wrapper cannot carry
        such a move yet, so the DRC half of the response is coupled to the move."""
        session_id = start_session(thermal_pcb_path).session_id
        session = get_session_manager().get(session_id).session
        assert session.apply_move("R1", 25.0, 20.0).success
        expected = session_status(session_id)
        assert expected.pending_moves == 1
        assert expected.drc_summary.total_violations > 0
        in_flight = threading.Event()
        release = threading.Event()
        _park_held_thread_inside(monkeypatch, "get_drc_summary", in_flight, release)

        outcomes, other_blocked, errors = _run_with_held_call(
            held=lambda: session_status(session_id),
            other=lambda: undo_move(session_id),
            in_flight=in_flight,
            release=release,
        )

        assert errors == []
        held = outcomes["held"]
        assert held.success
        assert held.pending_moves == 1
        assert held.drc_summary == expected.drc_summary
        assert other_blocked, "a competing call landed between get_status() and get_drc_summary()"
        rollback_session(session_id)

    @pytest.mark.parametrize("clear_history", [False, True], ids=["no-moves", "undo-refused"])
    def test_undo_move_error_paths_release_the_lock(
        self, thermal_pcb_path: str, clear_history: bool
    ) -> None:
        session_id = start_session(thermal_pcb_path).session_id
        session = get_session_manager().get(session_id).session
        expected_error = "No moves to undo"
        if clear_history:
            apply_move(session_id, "U2", 75.0, 90.0)
            session.history.clear()
            expected_error = "Failed to undo move"

        result = undo_move(session_id)

        assert (result.success, result.error_message) == (False, expected_error)
        assert _lock_is_free(session)
        rollback_session(session_id)

    def test_commit_session_error_path_releases_the_lock(
        self, thermal_pcb_path: str, tmp_path: Path
    ) -> None:
        session_id = start_session(thermal_pcb_path).session_id
        session = get_session_manager().get(session_id).session
        apply_move(session_id, "U2", 75.0, 90.0)

        result = commit_session(session_id, str(tmp_path))

        assert not result.success
        assert result.error_message.startswith("Failed to commit session")
        assert _lock_is_free(session)
        rollback_session(session_id)


class TestSessionManagerExpiry:
    """Tests for session timeout and cleanup."""

    def test_cleanup_expired_sessions(self, session_pcb_path: str) -> None:
        """Test that expired sessions are cleaned up."""
        manager = get_session_manager()
        # Override timeout to very short duration
        original_timeout = manager.timeout_seconds
        manager.timeout_seconds = 0.1  # 100ms

        result = start_session(session_pcb_path)
        session_id = result.session_id
        assert len(manager) >= 1

        # Wait for session to expire
        time.sleep(0.2)

        # Cleanup should remove the session
        removed = manager.cleanup_expired()

        assert removed >= 1
        assert session_id not in manager

        # Restore timeout
        manager.timeout_seconds = original_timeout

    def test_cleanup_preserves_active_sessions(self, session_pcb_path: str) -> None:
        """Test that active sessions are not cleaned up."""
        manager = get_session_manager()

        result = start_session(session_pcb_path)
        session_id = result.session_id

        # Cleanup should not remove active session (not expired yet)
        removed = manager.cleanup_expired()

        assert removed == 0
        assert session_id in manager

        rollback_session(session_id)

    def test_cleanup_partial(self, session_pcb_path: str) -> None:
        """Test that only expired sessions are cleaned up."""
        manager = get_session_manager()
        original_timeout = manager.timeout_seconds
        manager.timeout_seconds = 0.1

        # Create first session
        result1 = start_session(session_pcb_path)
        session_id1 = result1.session_id

        # Wait for first to expire
        time.sleep(0.15)

        # Create second session (should be active)
        result2 = start_session(session_pcb_path)
        session_id2 = result2.session_id

        # Cleanup should only remove expired session
        removed = manager.cleanup_expired()

        assert removed >= 1
        assert session_id1 not in manager
        assert session_id2 in manager

        rollback_session(session_id2)
        manager.timeout_seconds = original_timeout


class TestSessionManagerContainerProtocol:
    """Tests for __len__ and __contains__ on SessionManager."""

    def test_len_empty(self) -> None:
        """Test __len__ on empty manager."""
        manager = get_session_manager()
        assert len(manager) == 0

    def test_len_after_create(self, session_pcb_path: str) -> None:
        """Test __len__ after creating sessions."""
        manager = get_session_manager()
        r1 = start_session(session_pcb_path)
        assert len(manager) == 1

        r2 = start_session(session_pcb_path)
        assert len(manager) == 2

        rollback_session(r1.session_id)
        rollback_session(r2.session_id)

    def test_contains(self, session_pcb_path: str) -> None:
        """Test __contains__ for session existence check."""
        manager = get_session_manager()
        result = start_session(session_pcb_path)

        assert result.session_id in manager
        assert "nonexistent" not in manager

        rollback_session(result.session_id)

    def test_list_sessions_returns_metadata(self, session_pcb_path: str) -> None:
        """Test that list_sessions returns SessionMetadata objects."""
        manager = get_session_manager()
        r1 = start_session(session_pcb_path)
        r2 = start_session(session_pcb_path)

        sessions = manager.list_sessions()

        assert len(sessions) == 2
        session_ids = {s.session_id for s in sessions}
        assert r1.session_id in session_ids
        assert r2.session_id in session_ids

        # Each item should be a SessionMetadata with expected attributes
        for s in sessions:
            assert hasattr(s, "session_id")
            assert hasattr(s, "pcb_path")
            assert hasattr(s, "session")
            assert hasattr(s, "initial_score")

        rollback_session(r1.session_id)
        rollback_session(r2.session_id)


class TestQueryMoveImprovingRecommendation:
    """Issue #7099: score_delta is real, so the improving-move branch is reachable."""

    def test_improving_move_recommendation(self, session_pcb_path: str) -> None:
        session_id = start_session(session_pcb_path).session_id
        result = query_move(session_id, "R1", 30.0, 30.0)

        assert result.score_delta < 0
        assert "Move improves placement score" in result.recommendation

        rollback_session(session_id)


class TestSharedSessionStore:
    """start_session and the context tools share one store (Issue #7121)."""

    CONTEXT_CALLS = {
        "record_decision": {"action": "move", "target": "R1"},
        "get_decision_history": {},
        "annotate_decision": {"decision_id": "dec_x", "feedback": "f"},
        "get_session_context": {},
        "create_checkpoint": {"name": "n"},
        "restore_checkpoint": {"checkpoint_id": "cp_x"},
        "get_session_summary": {},
    }

    @pytest.fixture
    def board(self, tmp_path: Path) -> Path:
        src = Path(__file__).parent / "fixtures" / "projects" / "test_project.kicad_pcb"
        dest = tmp_path / "board.kicad_pcb"
        dest.write_bytes(src.read_bytes())
        return dest

    @pytest.fixture
    def call(self):
        from kicad_tools.mcp.server import MCPServer

        return MCPServer().call_tool

    @pytest.fixture
    def sid(self, call, board: Path) -> str:
        result = call("start_session", {"pcb_path": str(board)})
        assert result["success"]
        return result["session_id"]

    @staticmethod
    def _position(path: Path, ref: str) -> tuple[float, float]:
        pcb = PCB.load(str(path))
        fp = next(f for f in pcb.footprints if f.reference == ref)
        return (fp.position[0], fp.position[1])

    def test_context_available_right_after_start(self, call, sid, board):
        ctx = call("get_session_context", {"session_id": sid})
        assert ctx["success"]
        full = call("get_session_context", {"session_id": sid, "detail_level": "full"})
        assert full["pcb_path"] == str(board.absolute())
        summary = call("get_session_summary", {"session_id": sid})
        assert f"PCB: {board.absolute()}" in summary["summary"]

    def test_intents_read_live(self, call, sid):
        call("declare_power_rail", {"session_id": sid, "net": "VIN", "voltage": 5.0})
        full = call("get_session_context", {"session_id": sid, "detail_level": "full"})
        assert "power_rail" in full["intents"]
        call("clear_intent", {"session_id": sid})
        full = call("get_session_context", {"session_id": sid, "detail_level": "full"})
        assert "power_rail" not in full["intents"]

    def test_unknown_ids_rejected(self, call):
        for tool, extra in self.CONTEXT_CALLS.items():
            result = call(tool, {"session_id": "nope", **extra})
            assert result["success"] is False, tool
            assert "Session not found: nope" in result["error_message"], tool

    @pytest.mark.parametrize("closer", ["commit", "rollback"])
    def test_context_closes_with_session(self, call, sid, tmp_path, closer):
        if closer == "commit":
            call(
                "commit_session", {"session_id": sid, "output_path": str(tmp_path / "o.kicad_pcb")}
            )
        else:
            call("rollback_session", {"session_id": sid})
        for tool, extra in self.CONTEXT_CALLS.items():
            result = call(tool, {"session_id": sid, **extra})
            assert result["success"] is False, tool
            assert f"Session not found: {sid}" in result["error_message"], tool

    def test_fresh_checkpoint_captures_live_state(self, call, sid):
        initial = get_session_manager().get(sid).initial_score
        result = call("create_checkpoint", {"session_id": sid, "name": "fresh"})
        assert result["success"]
        assert result["pending_moves"] == 0
        assert len(result["positions"]) == 3
        snap = get_session_manager().get(sid).context.snapshots[-1]
        assert snap.score == pytest.approx(initial)
        assert snap.pending_moves == 0

    def test_restore_checkpoint_rejects_unknown_checkpoint(self, call, sid):
        result = call("restore_checkpoint", {"session_id": sid, "checkpoint_id": "cp_nope"})
        assert result["success"] is False
        assert "Checkpoint not found: cp_nope" in result["error_message"]

    def test_restore_via_undo_path(self, call, sid, tmp_path):
        call("apply_move", {"session_id": sid, "ref": "R1", "x": 10, "y": 10})
        cp = call("create_checkpoint", {"session_id": sid, "name": "a"})["checkpoint_id"]
        call("apply_move", {"session_id": sid, "ref": "R1", "x": 40, "y": 20})
        restored = call("restore_checkpoint", {"session_id": sid, "checkpoint_id": cp})
        assert restored["success"]
        assert restored["pending_moves"] == 1
        assert restored["positions"]["R1"][:2] == [10, 10]
        # Restoring again is idempotent.
        again = call("restore_checkpoint", {"session_id": sid, "checkpoint_id": cp})
        assert again["success"] and again["pending_moves"] == 1
        out = tmp_path / "out.kicad_pcb"
        committed = call("commit_session", {"session_id": sid, "output_path": str(out)})
        assert committed["moves_applied"] == 1
        assert self._position(out, "R1") == pytest.approx((10.0, 10.0))

    def test_restore_via_reapply_path(self, call, sid):
        start = get_session_manager().get(sid).session._capture_state().positions
        call("apply_move", {"session_id": sid, "ref": "R1", "x": 10, "y": 10})
        cp = call("create_checkpoint", {"session_id": sid})["checkpoint_id"]
        call("undo_move", {"session_id": sid})
        call("apply_move", {"session_id": sid, "ref": "C1", "x": 30, "y": 30})
        restored = call("restore_checkpoint", {"session_id": sid, "checkpoint_id": cp})
        assert restored["success"]
        live = get_session_manager().get(sid).session._capture_state().positions
        assert live["R1"][:2] == (10, 10)
        assert live["C1"] == start["C1"]

    def test_restore_at_depth_zero(self, call, sid):
        cp = call("create_checkpoint", {"session_id": sid})["checkpoint_id"]
        call("apply_move", {"session_id": sid, "ref": "R1", "x": 10, "y": 10})
        restored = call("restore_checkpoint", {"session_id": sid, "checkpoint_id": cp})
        assert restored["success"]
        assert restored["pending_moves"] == 0

    def test_undo_resyncs_drc_engine(self, sid):
        # Driven on the session directly: the apply_move tool's DRC-delta
        # conversion currently fails when a move introduces a violation.
        session = get_session_manager().get(sid).session
        before = session.get_drc_summary()["total_violations"]
        session.apply_move("R1", 25, 15)
        assert session.get_drc_summary()["total_violations"] > before
        assert session.undo()
        assert session.get_drc_summary()["total_violations"] == before
