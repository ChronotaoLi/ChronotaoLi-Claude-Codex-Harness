"""Keep new Harness stop tests independent of diagnostic wording."""
import ast
from collections import Counter
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


def name_of(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def error_names(trees, names):
    classes = [node for tree in trees for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    while True:
        subclasses = {node.name for node in classes if any(name_of(base) in names for base in node.bases)}
        if subclasses <= names:
            return names
        names |= subclasses


def regex_assertions(module, tree, errors):
    # Cover imported aliases, qualified names, and subclasses declared in the test module.
    aliases = {alias.asname for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
               for alias in node.names if alias.asname and alias.name in errors}
    names = error_names([tree], errors | aliases)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or name_of(call.func) != "assertRaisesRegex":
            continue
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        exception = call.args[0] if call.args else keywords.get("expected_exception")
        if name_of(exception) not in names:
            continue
        regex = call.args[1] if len(call.args) > 1 else keywords.get("expected_regex")
        if regex is None:
            continue
        pattern = regex.value if isinstance(regex, ast.Constant) else ast.unparse(regex)
        scope = []
        parent = parents.get(call)
        while parent is not None:
            if isinstance(parent, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                scope.append(parent.name)
            parent = parents.get(parent)
        scope.reverse()
        for index, name in enumerate(scope):
            if name.startswith("test_"):
                scope = scope[:index + 1]
                break
        test_id = ".".join([module, *scope])
        yield (test_id, pattern), call.lineno


# Each legacy exception assertion is tied to its test and pattern. Values locate the
# producer or the call boundary where a later batch needs to trace the exception.
# Each tuple contains one entry per occurrence, even for repeated patterns.
ALLOWED = {
    ('test_adapter_permissions.AdapterPermissionTests.test_newline_paths_cannot_inject_permission_patterns', '路径不能包含换行符'): ('harness/adapters.py::claude_literal_worktree',),
    ('test_boundary_diagnostics.BoundaryDiagnosticsTests.test_removal_rejects_hidden_index_flags_before_touching_files', 'assume-unchanged/skip-worktree'): ('git.assert_removable_worktree (candidate: harness/git.py::assert_removable_worktree)', 'git.assert_removable_worktree (candidate: harness/git.py::assert_removable_worktree)'),
    ('test_boundary_diagnostics.BoundaryDiagnosticsTests.test_removal_hashes_same_size_bytes_with_restored_mtime', '内容与 HEAD 不同'): ('git.assert_removable_worktree (candidate: harness/git.py::assert_removable_worktree)',),
    ('test_boundary_diagnostics.BoundaryDiagnosticsTests.test_removal_allows_ignored_and_rejects_untracked_and_staged_data', '未被忽略的未跟踪文件.*untracked.log'): ('git.assert_removable_worktree',),
    ('test_boundary_diagnostics.BoundaryDiagnosticsTests.test_removal_allows_ignored_and_rejects_untracked_and_staged_data', '索引与 HEAD 不同'): ('git.assert_removable_worktree (candidate: harness/git.py::assert_removable_worktree)',),
    ('test_boundary_diagnostics.BoundaryDiagnosticsTests.test_removal_rejects_deleted_files_executable_bits_and_replacement_symlinks', '不能移除'): ('git.assert_removable_worktree (candidate: harness/git.py::assert_removable_worktree)',),
    ('test_boundary_diagnostics.BoundaryDiagnosticsTests.test_removal_reads_dangling_link_targets_and_binary_blob_bytes', '内容与 HEAD 不同'): ('git.assert_removable_worktree (candidate: harness/git.py::assert_removable_worktree)',),
    ('test_boundary_diagnostics.BoundaryDiagnosticsTests.test_removal_rejects_gitlinks_even_when_submodule_directory_is_absent', 'submodule'): ('git.assert_removable_worktree',),
    ('test_boundary_diagnostics.ConfigurationDiagnosticsTests.test_shared_configuration_is_validated_before_asset_access', 'shared'): ('harness/config.py::Config.validate', 'harness/config.py::Config.validate'),
    ('test_boundary_diagnostics.ConfigurationDiagnosticsTests.test_shared_configuration_is_validated_before_asset_access', "f'shared\\\\.{key}'"): ('harness/config.py::Config.validate', 'harness/config.py::Config.validate'),
    ('test_checkpoint_batches.CheckpointBatchTests.test_resolution_before_ledger_recovers_only_approved_rows', 'incomplete'): ('self.rt.progress_packet',),
    ('test_checkpoint_batches.CheckpointBatchTests.test_resolution_tampering_and_duplicate_batch_fail_closed', 'duplicate'): ('self.rt.progress_packet',),
    ('test_checkpoint_reads.CheckpointReadTests.test_next_operation_rechecks_every_private_artifact', 'message'): ('self.runtime.progress_packet',),
    ('test_checkpoint_reads.CheckpointReadTests.test_reused_manifest_keeps_exact_batch_digest_and_ledger_bindings', 'manifest changed'): ('self.runtime.progress_packet',),
    ('test_checkpoint_reads.CheckpointReadTests.test_reused_manifest_keeps_exact_batch_digest_and_ledger_bindings', 'ledger is incomplete'): ('self.runtime.progress_packet',),
    ('test_command_admission.CommandAdmissionTests.test_missing_receipt_blocks_even_confirmed_exit', 'evidence incomplete'): ('harness/command_server.py::Broker._prior_evidence',),
    ('test_command_admission.CommandAdmissionTests.test_parent_budget_rejects_without_intent', 'budget exhausted'): ('harness/command_server.py::Broker._admit',),
    ('test_command_admission.CommandAdmissionTests.test_receipt_write_failure_blocks_next_call', 'evidence incomplete'): ('harness/command_server.py::Broker._prior_evidence',),
    ('test_command_admission.CommandAdmissionTests.test_output_tampering_blocks_next_call', 'evidence incomplete'): ('harness/command_server.py::Broker._prior_evidence',),
    ('test_command_admission.AdmissionLockTests.test_manifest_creates_a_private_empty_lock_and_refuses_an_existing_one', 'admission lock already exists'): ('harness/command_server.py::create_manifest',),
    ('test_command_cwd_requirements.CommandStopShapeTests.test_command_objects_pass_and_a_bare_argv_or_another_shape_does_not', "f'data\\\\.{field}$'"): ('harness/stops.py::validate',),
    ('test_command_requirements.CommandRequirementsTests.test_requirements_immutable_for_existing_tasks', 'required_commands'): ('harness/contracts.py::validate_revision',),
    ('test_command_shape.CommandShapeTests.test_object_shape_and_argv_rules_are_refused_with_their_field_path', 'verification.commands'): ('harness/commands.py::validate_commands',),
    ('test_command_shape.ContractCommandShapeTests.test_a_blank_cwd_is_refused_by_both_the_format_check_and_validate_commands', 'cwd'): ('harness/contracts.py::validate',),
    ('test_command_shape.ContractCommandShapeTests.test_a_blank_cwd_is_refused_by_both_the_format_check_and_validate_commands', '\\[0\\]\\.cwd'): ('harness/commands.py::_validate_cwd',),
    ('test_command_shape.ContractCommandShapeTests.test_missing_cwd_extra_keys_and_bare_argv_are_refused_by_the_task_contract', 'task\\.required_commands\\[0\\]'): ('harness/contracts.py::validate_structure',),
    ('test_command_shape.ContractCommandShapeTests.test_one_argv_in_two_directories_is_two_plan_commands_and_one_pair_twice_is_a_duplicate', '重复|duplicate'): ('harness/contracts.py::validate_plan',),
    ('test_config_changes.ConfigChangesTests.test_new_configuration_gets_defaults_but_incomplete_saved_snapshot_is_rejected', '配置快照字段缺失'): ('harness/config.py::Config.resume_changes',),
    ('test_config_changes.ConfigChangesTests.test_unknown_keys_including_removed_ones_are_rejected_without_hints', "f'未知配置键：runtime.{key}'"): ('config.resume_changes',),
    ('test_config_changes.ConfigChangesTests.test_resume_rejects_model_acceptance_and_other_fixed_config_changes', '配置已改变'): ('harness/config.py::Config.resume_changes',),
    ('test_config_changes.ConfigChangesTests.test_resume_compares_worker_grants_as_a_multiset_of_exact_directory_and_argv_pairs', '配置已改变'): ('grants (candidate: harness/config.py::Config.resume_changes)',),
    ('test_config_changes.ConfigChangesTests.test_resume_requires_verification_and_setup_commands_unchanged_in_order_and_directory', '配置已改变'): ('self.resumed (candidate: harness/config.py::Config.resume_changes)',),
    ('test_config_changes.ConfigChangesTests.test_adapter_rejects_codex_worker_even_if_config_was_mutated', '不能配置为 worker'): ('harness/adapters.py::CLIBackend.command',),
    ('test_config_changes.ConfigChangesTests.test_provider_projection_preserves_identity_and_structure_with_local_bounds', 'duplicate entries'): ('validate',),
    ('test_config_changes.ConfigChangesTests.test_provider_projection_preserves_identity_and_structure_with_local_bounds', 'array length'): ('validate',),
    ('test_decision_text_recovery.DecisionTextRecoveryTests.test_projected_question_and_raw_source_both_remain_bound', 'does not match operator blocker'): ('harness/decisions.py::DecisionRecovery._decision_source',),
    ('test_delete_path.DeletePathBrokerTests.test_unavailable_without_task_scope_and_hidden_from_tool_list', 'no current task scope'): ('unscoped.delete_path (candidate: harness/command_server.py::Broker._delete_scope)',),
    ('test_delete_path.DeletePathBrokerTests.test_commands_and_deletions_share_admission_and_evidence', 'evidence incomplete'): ('attempt', 'broker.delete_path'),
    ('test_delete_path.DeletePathInterruptionTests.test_lost_receipt_blocks_only_its_own_dispatch', 'evidence incomplete'): ('attempt',),
    ('test_delete_path.DeletePathRoleTests.test_worker_tool_follows_the_manifest_scope', 'delete_path task scope'): ('harness/command_server.py::create_manifest',),
    ('test_delete_path.DeletePathLifecycleTests.test_ledger_scope_change_refuses_deletion', 'no longer matches the run ledger'): ('broker.delete_path (candidate: harness/command_server.py::Broker._delete_scope)',),
    ('test_file_tools.FileToolsTests.test_large_integer_is_valid_and_depth_limit_is_tool_error', 'parser capabilities'): ('harness/file_tools.py::json_check', 'harness/file_tools.py::json_check'),
    ('test_file_tools.FileToolsTests.test_nonfiles_missing_and_size_limits', 'regular file'): ('json_check',),
    ('test_file_tools.FileToolsTests.test_nonfiles_missing_and_size_limits', 'limit'): ('json_check',),
    ('test_fresh_verification.FreshVerificationConfigTests.test_fresh_checkout_and_setup_require_valid_explicit_configuration', 'verification'): ('harness/config.py::Config.validate',),
    ('test_git_invocation.WorktreeCreationTests.test_failed_binding_capture_still_checks_ordinary_and_multiline_registrations', 'fixture binding capture failure'): ('harness/git.py::git_bytes, propagated or wrapped by add_worktree',),
    ('test_git_repairs.GitBoundaryRepairsTests.test_snapshot_rejects_newly_staged_gitlink_even_without_directory', '不支持 submodule：submodule'): ('harness/git.py::_reject_indexed_submodules',),
    ('test_invalid_output_redo.ReviewFindingRegressionTests.test_overflowing_number_is_an_ordinary_invalid_delivery', '非有限数'): ('harness/util.py::dump',),
    ('test_memory_changes.KnowledgeMemoryTests.test_promotion_scope_conflict_keeps_the_shared_error_and_previous_record', '记忆 key 已绑定其他作用域'): ('self.promote (candidate: harness/memory.py::Memory._insert)',),
    ('test_memory_changes.KnowledgeMemoryTests.test_changed_source_prevents_promotion_after_review', '审阅后改变'): ('self.promote (candidate: harness/memory.py::Memory._check_proposals)',),
    ('test_memory_changes.KnowledgeMemoryTests.test_source_must_belong_to_accepted_commit', '接受的提交'): ('self.promote',),
    ('test_memory_changes.KnowledgeMemoryTests.test_operator_collision_rejects_entire_promotion_batch', '操作者'): ('self.memory.check_proposals', 'self.promote'),
    ('test_memory_retrieval_updates.RetrievalUpdatesTests.test_source_limits_and_symlinks_are_rejected', '过大'): ('harness/memory.py::bind_source_files',),
    ('test_memory_retrieval_updates.RetrievalUpdatesTests.test_source_limits_and_symlinks_are_rejected', '十个'): ('harness/memory.py::bind_source_files',),
    ('test_memory_retrieval_updates.RetrievalUpdatesTests.test_source_limits_and_symlinks_are_rejected', '符号链接'): ('harness/memory.py::bind_source_files', 'harness/memory.py::bind_source_files'),
    ('test_memory_retrieval_updates.RetrievalUpdatesTests.test_raw_binding_does_not_invoke_filters_when_git_reports_clean', '原始字节不同'): ('harness/memory.py::bind_source_files',),
    ('test_memory_scope.MemoryScopeTests.test_cross_scope_key_collisions_leave_records_and_operations_unchanged', '作用域'): ('harness/memory.py::Memory._insert',),
    ('test_memory_scope.MemoryScopeTests.test_legacy_task_scope_is_inferred_for_key_replacement', '作用域'): ('harness/memory.py::Memory._insert', 'harness/memory.py::Memory._insert'),
    ('test_operations.OperationRecordTests.test_exclusive_creation_never_overwrites_an_existing_record', '不能改绑'): ('harness/operations.py::OperationRecord.link',),
    ('test_operator_decisions.OperatorDecisionTests.test_registration_requires_current_question_but_existing_request_survives_advance', 'stale decision source'): ('harness/decisions.py::DecisionRecovery.register_decision_request',),
    ('test_permission_diagnostics.PermissionDiagnosticsTests.test_unknown_evidence_and_invalid_command_never_grant_permission', 'must be {cwd, argv}'): ('harness/permission_diagnostics.py::command_capability_projection',),
    ('test_private_state.PrivateStateTests.test_the_control_file_is_read_once_without_waiting_following_or_reading_past_its_limit', '私有状态控制路径类型无效'): ('ensure_private_state',),
    ('test_private_state.PrivateStateTests.test_the_control_file_is_read_once_without_waiting_following_or_reading_past_its_limit', '私有忽略控制文件冲突'): ('ensure_private_state (candidate: harness/private_state.py::_initialize)',),
    ('test_progress_checkpoints.ProgressTests.test_accepted_checkpoint_index_is_retrievable_and_still_checks_integrity', 'cached evidence changed'): ('rt.progress_packet (candidate: harness/progress.py::ProgressRecovery._validate_checkpoint_record)',),
    ('test_progress_checkpoints.ProgressTests.test_checkpoint_index_corruption_is_not_overwritten', 'checkpoint index changed'): ('rt.progress_packet (candidate: harness/progress.py::ProgressRecovery._checkpoint_index)',),
    ('test_progress_checkpoints.ProgressTests.test_freshness_origin_stays_bound_to_original_dispatch', 'freshness origin'): ('self.runtime.progress_packet (candidate: harness/progress.py::ProgressRecovery._validate_checkpoint_record)',),
    ('test_protocol_repairs.OutputContractTests.test_exposed_plan_format_does_not_mask_scope_or_dag_failures', 'first'): ('validate_plan',),
    ('test_protocol_repairs.OutputContractTests.test_exposed_constraints_follow_the_local_contract', 'response.summary'): ('validate_work_contract',),
    ('test_protocol_repairs.OutputContractTests.test_hard_boundaries_take_priority_over_format_defects', 'first'): ('validate',),
    ('test_protocol_repairs.OutputContractTests.test_worker_semantics_cannot_be_repaired_as_formatting', 'blocker_kind'): ('validate_work_contract (candidate: harness/contracts.py::validate_work_semantics)',),
    ('test_recovery_projection.RecoveryProjectionTests.test_missing_invocation_evidence_is_rejected_without_inventing_recovery_state', 'invocation accounting is invalid'): ('harness/recovery.py::worker_recovery_context', 'harness/recovery.py::worker_recovery_context'),
    ('test_role_turn_limits.RoleTurnLimitTests.test_invalid_role_limits_fail_before_dispatch', 'claude_max_turns_by_role'): ('harness/config.py::Config.validate',),
    ('test_role_turn_limits.RoleTurnLimitTests.test_snapshot_without_role_table_is_rejected_without_default_inference', '快照字段缺失'): ('harness/config.py::Config.resume_changes', 'harness/config.py::Config.resume_changes'),
    ('test_runtime_changes.RuntimeChangesTests.test_archive_refuses_symlink_ancestor_without_reset', '符号链接祖先'): ('git.archive_and_reset',),
    ('test_scope_boundary.AppendFieldsTests.test_update_appends_paths_and_commands_in_order_without_duplicates', '未接受'): ('harness/contracts.py::apply_revision',),
    ('test_scope_boundary.ProtectedAliasTests.test_alias_names_are_refused_by_name_and_wildcards_fall_to_the_candidate_check', '受保护路径'): ('git.validate_scope_pattern',),
    ('test_scope_extensions.ScopeExtensionContractTests.test_explicit_scope_only_enlarges_new_task_choices', '追加'): ('harness/contracts.py::validate_revision',),
    ('test_worker_summary_bounds.WorkerSummaryContractTests.test_summary_has_its_own_bound_while_shared_detail_fields_keep_theirs', 'response.summary'): ('validate_work_contract', 'validate_work_contract', 'validated_review'),
    ('test_worker_summary_bounds.WorkerSummaryContractTests.test_summary_has_its_own_bound_while_shared_detail_fields_keep_theirs', "f'response.{field}'"): ('validate_work_contract',),
    ('test_workspace_inputs.WorkspaceInputsTests.test_name_check_uses_each_target_parent_rule', 'naming semantics are unobserved'): ('workspace_input_names.check_destination_layout (candidate: harness/workspace_input_names.py::_conflict)',),
    ('test_workspace_inputs.WorkspaceInputsTests.test_unobserved_alias_checks_children_of_existing_directory', 'naming semantics are unobserved'): ('workspace_input_names.check_destination_layout (candidate: harness/workspace_input_names.py::_conflict)', 'workspace_input_names.check_destination_layout (candidate: harness/workspace_input_names.py::_conflict)'),
    ('test_workspace_inputs.WorkspaceInputsTests.test_unobserved_layout_checks_two_spellings_of_the_same_bytes', 'destination layout may conflict'): ('workspace_input_names.check_destination_layout (candidate: harness/workspace_input_names.py::_conflict)',),
}


class TextAssertionTests(unittest.TestCase):
    def test_harness_exceptions_use_structured_assertions(self):
        package = sorted((ROOT / "harness").rglob("*.py"))
        errors = error_names([ast.parse(path.read_bytes()) for path in package], {"HarnessError"})
        seen = Counter()
        unexpected = []
        for path in sorted((ROOT / "tests").glob("*.py")):
            for key, line in regex_assertions(path.stem, ast.parse(path.read_bytes()), errors):
                seen[key] += 1
                if seen[key] > len(ALLOWED.get(key, ())):
                    unexpected.append(f"{path.name}:{line} {key[0]} {key[1]!r}")
        self.assertFalse(unexpected, "Use structured stop assertions:\n" + "\n".join(unexpected))
        stale = [key for key, sites in ALLOWED.items() if seen[key] < len(sites)]
        self.assertFalse(stale, f"Remove unused entries from ALLOWED: {stale!r}")
