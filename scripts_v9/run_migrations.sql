-- SAHOOL migrations runner generated from migrations/MANIFEST.txt
-- Do not edit manually; MANIFEST.txt is the single source of truth.
-- Usage: psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts_v9/run_migrations.sql
\set ON_ERROR_STOP on
\timing on

\echo '═══ 1. init_v8.sql ═══'
\i migrations/init_v8.sql

\echo '═══ 2. v9_foundation.sql ═══'
\i migrations/v9_foundation.sql

\echo '═══ 3. v9_auth_improvements.sql ═══'
\i migrations/v9_auth_improvements.sql

\echo '═══ 4. v9_new_tables.sql ═══'
\i migrations/v9_new_tables.sql

\echo '═══ 5. v9_onboarding.sql ═══'
\i migrations/v9_onboarding.sql

\echo '═══ 6. v9_market.sql ═══'
\i migrations/v9_market.sql

\echo '═══ 7. v9_automation.sql ═══'
\i migrations/v9_automation.sql

\echo '═══ 8. v9_automation_persistence.sql ═══'
\i migrations/v9_automation_persistence.sql

\echo '═══ 9. v9_odoo_bridge.sql ═══'
\i migrations/v9_odoo_bridge.sql

\echo '═══ 10. v9_edge_idempotency.sql ═══'
\i migrations/v9_edge_idempotency.sql

\echo '═══ 11. v9_edge_occurred_at.sql ═══'
\i migrations/v9_edge_occurred_at.sql

\echo '═══ 12. v9_rls_tenant_isolation.sql ═══'
\i migrations/v9_rls_tenant_isolation.sql

\echo '═══ 13. v10_command_store_lifecycle.sql ═══'
\i migrations/v10_command_store_lifecycle.sql

\echo '═══ 14. v9_lifecycle_occurred_at.sql ═══'
\i migrations/v9_lifecycle_occurred_at.sql

\echo '═══ 15. v11_events_bus.sql ═══'
\i migrations/v11_events_bus.sql

\echo '═══ 16. v12_trueup_sharing.sql ═══'
\i migrations/v12_trueup_sharing.sql

\echo '═══ 17. v13_geospatial_core.sql ═══'
\i migrations/v13_geospatial_core.sql

\echo '═══ 18. v14_imagery_storage.sql ═══'
\i migrations/v14_imagery_storage.sql

\echo '═══ 19. v9_rls_force_all.sql ═══'
\i migrations/v9_rls_force_all.sql

\echo '═══ 20. v15_offline_synced_operations.sql ═══'
\i migrations/v15_offline_synced_operations.sql

\echo '═══ 21. v16_workflow_state.sql ═══'
\i migrations/v16_workflow_state.sql

\echo '═══ 22. v17_workflow_state_full.sql ═══'
\i migrations/v17_workflow_state_full.sql

\echo '═══ 23. v18_entity_ids_text.sql ═══'
\i migrations/v18_entity_ids_text.sql

\echo '═══ 24. v19_farms.sql ═══'
\i migrations/v19_farms.sql

\echo '═══ 25. v20_automation_tables.sql ═══'
\i migrations/v20_automation_tables.sql

\echo '═══ 26. v21_mfa.sql ═══'
\i migrations/v21_mfa.sql

\echo '═══ 27. v22_inventory.sql ═══'
\i migrations/v22_inventory.sql

\echo '═══ 28. v23_equipment.sql ═══'
\i migrations/v23_equipment.sql

\echo '═══ 29. v24_iot_devices.sql ═══'
\i migrations/v24_iot_devices.sql

\echo '═══ 30. v25_irrigation.sql ═══'
\i migrations/v25_irrigation.sql

\echo '═══ 31. v26_master_data.sql ═══'
\i migrations/v26_master_data.sql

\echo '═══ 32. v27_gis_enforce.sql ═══'
\i migrations/v27_gis_enforce.sql

\echo '═══ 33. v28_settings.sql ═══'
\i migrations/v28_settings.sql

\echo '═══ 34. v29_documents.sql ═══'
\i migrations/v29_documents.sql

\echo '═══ 35. v30_fields_geometry.sql ═══'
\i migrations/v30_fields_geometry.sql

\echo '═══ 36. v31_fields_manager.sql ═══'
\i migrations/v31_fields_manager.sql

\echo '═══ 37. v32_seasons.sql ═══'
\i migrations/v32_seasons.sql

\echo '═══ 38. v33_fields_extended.sql ═══'
\i migrations/v33_fields_extended.sql

\echo '═══ 39. v34_farms_org.sql ═══'
\i migrations/v34_farms_org.sql

\echo '═══ 40. v35_activities.sql ═══'
\i migrations/v35_activities.sql

\echo '═══ 41. v36_alerts.sql ═══'
\i migrations/v36_alerts.sql

\echo '═══ 42. v37_fields_advanced.sql ═══'
\i migrations/v37_fields_advanced.sql

\echo '═══ 43. v38_notif_channels.sql ═══'
\i migrations/v38_notif_channels.sql

\echo '═══ 44. v39_season_simulation.sql ═══'
\i migrations/v39_season_simulation.sql

\echo '═══ 45. v40_verification.sql ═══'
\i migrations/v40_verification.sql

\echo '═══ 46. v41_fields_irrigation.sql ═══'
\i migrations/v41_fields_irrigation.sql

\echo '═══ 47. v42_seasons_kpis.sql ═══'
\i migrations/v42_seasons_kpis.sql

\echo '═══ 48. v43_fields_geom_index.sql ═══'
\i migrations/v43_fields_geom_index.sql

\echo '═══ 49. v44_one_active_season.sql ═══'
\i migrations/v44_one_active_season.sql

\echo '═══ 50. v45_activity_season_fk.sql ═══'
\i migrations/v45_activity_season_fk.sql

\echo '═══ 51. v46_lifecycle_event_sync.sql ═══'
\i migrations/v46_lifecycle_event_sync.sql

\echo '═══ 52. v47_schema_integrity.sql ═══'
\i migrations/v47_schema_integrity.sql

\echo '═══ 53. v48_activity_season_fk_dlq.sql ═══'
\i migrations/v48_activity_season_fk_dlq.sql

\echo '═══ 54. v49_zone_key_recommendation_outcomes.sql ═══'
\i migrations/v49_zone_key_recommendation_outcomes.sql

\echo '═══ 55. v50_soil_lab_tests.sql ═══'
\i migrations/v50_soil_lab_tests.sql

\echo '═══ 56. v51_review_round2_fixes.sql ═══'
\i migrations/v51_review_round2_fixes.sql

\echo '═══ 57. v52_season_agronomy_fields.sql ═══'
\i migrations/v52_season_agronomy_fields.sql

\echo '═══ 58. v53_field_state_projection.sql ═══'
\i migrations/v53_field_state_projection.sql

\echo '═══ 59. v54_imagery_ndvi_value.sql ═══'
\i migrations/v54_imagery_ndvi_value.sql

\echo '═══ 60. v55_field_state_agronomic.sql ═══'
\i migrations/v55_field_state_agronomic.sql

\echo '═══ 61. v9_append_only_enforcement.sql ═══'
\i migrations/v9_append_only_enforcement.sql

\echo '═══ 62. v56_rls_dynamic_all.sql ═══'
\i migrations/v56_rls_dynamic_all.sql

\echo '═══ 63. v57_rls_dynamic_indexes.sql ═══'
\i migrations/v57_rls_dynamic_indexes.sql

\echo '═══ 64. v58_field_boundary_quality.sql ═══'
\i migrations/v58_field_boundary_quality.sql

\echo '═══ 65. v59_boundary_topology_fn.sql ═══'
\i migrations/v59_boundary_topology_fn.sql

\echo '═══ 66. v60_event_snapshots.sql ═══'
\i migrations/v60_event_snapshots.sql

\echo '═══ 67. v61_fields_row_version.sql ═══'
\i migrations/v61_fields_row_version.sql

\echo '═══ 68. v62_field_lifecycle_null_season_guard.sql ═══'
\i migrations/v62_field_lifecycle_null_season_guard.sql

\echo '═══ 69. v63_events_seq_deterministic_order.sql ═══'
\i migrations/v63_events_seq_deterministic_order.sql

\echo '═══ 70. v64_seasons_row_version.sql ═══'
\i migrations/v64_seasons_row_version.sql

\echo '═══ 71. v65_harvest_traceability.sql ═══'
\i migrations/v65_harvest_traceability.sql

\echo '═══ 72. v66_dispatch_decisions.sql ═══'
\i migrations/v66_dispatch_decisions.sql

\echo '═══ 73. v67_dispatch_hardening.sql ═══'
\i migrations/v67_dispatch_hardening.sql

\echo '═══ 74. v68_execution_ledger.sql ═══'
\i migrations/v68_execution_ledger.sql

\echo '═══ 75. v69_decision_policies.sql ═══'
\i migrations/v69_decision_policies.sql

\echo '═══ 76. v70_rls_with_check_propagate.sql ═══'
\i migrations/v70_rls_with_check_propagate.sql

\echo '═══ 77. v71_rls_missing_tables.sql ═══'
\i migrations/v71_rls_missing_tables.sql

\echo '═══ 78. v72_event_outbox_rls.sql ═══'
\i migrations/v72_event_outbox_rls.sql

\echo '═══ 79. v73_weather_automation_rls.sql ═══'
\i migrations/v73_weather_automation_rls.sql

\echo '═══ 80. v74_weather_intelligence.sql ═══'
\i migrations/v74_weather_intelligence.sql

\echo '═══ 81. v75_work_orders.sql ═══'
\i migrations/v75_work_orders.sql

\echo '═══ 82. v76_crop_kc_timeseries.sql ═══'
\i migrations/v76_crop_kc_timeseries.sql

\echo '═══ 83. v77_recommendations.sql ═══'
\i migrations/v77_recommendations.sql

\echo '═══ 84. v78_decision_record.sql ═══'
\i migrations/v78_decision_record.sql

\echo '═══ 85. v79_outcome_record.sql ═══'
\i migrations/v79_outcome_record.sql

\echo '═══ 86. v80_calibration_override.sql ═══'
\i migrations/v80_calibration_override.sql

\echo '═══ 87. v81_actuator_command_dedup.sql ═══'
\i migrations/v81_actuator_command_dedup.sql

\echo '═══ 88. v82_lineage_link.sql ═══'
\i migrations/v82_lineage_link.sql

\echo '═══ 89. v83_notification_delivery.sql ═══'
\i migrations/v83_notification_delivery.sql

\echo '═══ 90. v84_calibration_audit.sql ═══'
\i migrations/v84_calibration_audit.sql

\echo '═══ 91. v85_nl_gis_audit.sql ═══'
\i migrations/v85_nl_gis_audit.sql

\echo '═══ 92. v86_calibration_evidence_trigger.sql ═══'
\i migrations/v86_calibration_evidence_trigger.sql

\echo '═══ 93. v87_audit_log_tenant.sql ═══'
\i migrations/v87_audit_log_tenant.sql

\echo '═══ 94. v88_field_owner_function.sql ═══'
\i migrations/v88_field_owner_function.sql

\echo '═══ 95. v89_invitations.sql ═══'
\i migrations/v89_invitations.sql

\echo '═══ 96. v90_break_glass.sql ═══'
\i migrations/v90_break_glass.sql

\echo '═══ 97. v91_workflow_compensation_failures.sql ═══'
\i migrations/v91_workflow_compensation_failures.sql

\echo '═══ 98. v92_offline_pending_ops.sql ═══'
\i migrations/v92_offline_pending_ops.sql

\echo '═══ 99. v93_processed_events.sql ═══'
\i migrations/v93_processed_events.sql

\echo '═══ 100. v94_scouting_pins.sql ═══'
\i migrations/v94_scouting_pins.sql

\echo '═══ 101. v95_prescriptions.sql ═══'
\i migrations/v95_prescriptions.sql

\echo '═══ 102. v96_spatial_geometry_integrity.sql ═══'
\i migrations/v96_spatial_geometry_integrity.sql

\echo '═══ 103. v97_user_self_with_check.sql ═══'
\i migrations/v97_user_self_with_check.sql

\echo '═══ 104. v98_water_ledger.sql ═══'
\i migrations/v98_water_ledger.sql

\echo '═══ 105. v99_imagery_spectral_indices.sql ═══'
\i migrations/v99_imagery_spectral_indices.sql

\echo '═══ 106. v100_farm_operations_ledger.sql ═══'
\i migrations/v100_farm_operations_ledger.sql

\echo '═══ 107. v101_farm_budget_costing.sql ═══'
\i migrations/v101_farm_budget_costing.sql

\echo '═══ 108. v102_farm_closed_loop.sql ═══'
\i migrations/v102_farm_closed_loop.sql

\echo '═══ 109. v103_fields_planting_date.sql ═══'
\i migrations/v103_fields_planting_date.sql

\echo '═══ 110. v104_fields_create_contract.sql ═══'
\i migrations/v104_fields_create_contract.sql

\echo '═══ 111. v105_enterprise_imagery_best_practices.sql ═══'
\i migrations/v105_enterprise_imagery_best_practices.sql

\echo '═══ 112. v_ai_recommendation_runtime.sql ═══'
\i migrations/v_ai_recommendation_runtime.sql

\echo '═══ 113. v106_phase9_10_runtime_strengthening.sql ═══'
\i migrations/v106_phase9_10_runtime_strengthening.sql

\echo '═══ 114. v107_phase9_10_event_drift_hardening.sql ═══'
\i migrations/v107_phase9_10_event_drift_hardening.sql

\echo '═══ 115. v108_phase10_feature_store_model_registry_runtime.sql ═══'
\i migrations/v108_phase10_feature_store_model_registry_runtime.sql

\echo '═══ 116. v109_phase9_iot_execution_adapters.sql ═══'
\i migrations/v109_phase9_iot_execution_adapters.sql

\echo '═══ 117. v110_phase12_plugin_sandbox_runtime.sql ═══'
\i migrations/v110_phase12_plugin_sandbox_runtime.sql

\echo '═══ 118. v111_phase11_federated_agent_runtime.sql ═══'
\i migrations/v111_phase11_federated_agent_runtime.sql

\echo '═══ 119. v112_mobile_offline_sync_runtime.sql ═══'
\i migrations/v112_mobile_offline_sync_runtime.sql

\echo '═══ 120. v113_phase_runtime_workers_jobs.sql ═══'
\i migrations/v113_phase_runtime_workers_jobs.sql

\echo '═══ 121. v114_cloud_native_gis_best_practices.sql ═══'
\i migrations/v114_cloud_native_gis_best_practices.sql

\echo '═══ 122. v115_precision_agriculture_phase6.sql ═══'
\i migrations/v115_precision_agriculture_phase6.sql

\echo '═══ 123. v116_enterprise_gis_phase7.sql ═══'
\i migrations/v116_enterprise_gis_phase7.sql

\echo '═══ 124. v117_global_scale_phase8.sql ═══'
\i migrations/v117_global_scale_phase8.sql

\echo '═══ 125. v118_phase9_autonomous_farm_os.sql ═══'
\i migrations/v118_phase9_autonomous_farm_os.sql

\echo '═══ 126. v119_phase10_continuous_learning.sql ═══'
\i migrations/v119_phase10_continuous_learning.sql

\echo '═══ 127. v120_phase11_federated_agents.sql ═══'
\i migrations/v120_phase11_federated_agents.sql

\echo '═══ 128. v121_marketplace_ecosystem.sql ═══'
\i migrations/v121_marketplace_ecosystem.sql

\echo '═══ 129. v122_rls_with_check_session_unification.sql ═══'
\i migrations/v122_rls_with_check_session_unification.sql

\echo '═══ 130. v123_rls_with_check_preserve_using.sql ═══'
\i migrations/v123_rls_with_check_preserve_using.sql

\echo '═══ 131. v124_tenant_ai_policies.sql ═══'
\i migrations/v124_tenant_ai_policies.sql

\echo '═══ 132. v125_tenant_ai_capabilities.sql ═══'
\i migrations/v125_tenant_ai_capabilities.sql

\echo '═══ 133. v126_agent_tool_audit.sql ═══'
\i migrations/v126_agent_tool_audit.sql

\echo '═══ 134. v127_evidence_context_hardening.sql ═══'
\i migrations/v127_evidence_context_hardening.sql

\echo '═══ 135. v128_mfa_hardening.sql ═══'
\i migrations/v128_mfa_hardening.sql

\echo '═══ 136. v129_mfa_hardening_followup.sql ═══'
\i migrations/v129_mfa_hardening_followup.sql

\echo '═══ 137. v130_soil_lab_evidence_hardening.sql ═══'
\i migrations/v130_soil_lab_evidence_hardening.sql

\echo '═══ 138. v131_imagery_quality_metadata.sql ═══'
\i migrations/v131_imagery_quality_metadata.sql

\echo '═══ 139. v132_field_state_recompute_provenance.sql ═══'
\i migrations/v132_field_state_recompute_provenance.sql

\echo '═══ 140. v133_actuation_killswitch.sql ═══'
\i migrations/v133_actuation_killswitch.sql
\echo '═══ 141. v134_fields_geometry_integrity.sql ═══'
\i migrations/v134_fields_geometry_integrity.sql
\echo '═══ 142. v135_workflow_state_lease.sql ═══'
\i migrations/v135_workflow_state_lease.sql
\echo '═══ 143. v136_irrigation_runs.sql ═══'
\i migrations/v136_irrigation_runs.sql
\echo '═══ 144. v138_offline_pending_ops_terminal.sql ═══'
\i migrations/v138_offline_pending_ops_terminal.sql
\echo '═══ 145. v139_field_geometry_history_append_only.sql ═══'
\i migrations/v139_field_geometry_history_append_only.sql
\echo '═══ 146. v140_outbox_delivery_attempts.sql ═══'
\i migrations/v140_outbox_delivery_attempts.sql
\echo '═══ 147. v141_mfa_totp_antireplay.sql ═══'
\i migrations/v141_mfa_totp_antireplay.sql
\echo '═══ 148. v142_raster_assets_dedup_traceability.sql ═══'
\i migrations/v142_raster_assets_dedup_traceability.sql
\echo '═══ 149. v143_raster_assets_lifecycle_lineage.sql ═══'
\i migrations/v143_raster_assets_lifecycle_lineage.sql
\echo '═══ 150. v144_backfill_runs.sql ═══'
\i migrations/v144_backfill_runs.sql
\echo '═══ 151. v145_raster_assets_product_dedup.sql ═══'
\i migrations/v145_raster_assets_product_dedup.sql
\echo '═══ 152. v146_backfill_runs_outcome_counters.sql ═══'
\i migrations/v146_backfill_runs_outcome_counters.sql
\echo '═══ 153. v147_backfill_runs_source_landsat_thermal.sql ═══'
\i migrations/v147_backfill_runs_source_landsat_thermal.sql
\echo '═══ 154. v148_field_evidence_snapshots.sql ═══'
\i migrations/v148_field_evidence_snapshots.sql
\echo '═══ 155. v149_evidence_graph_nodes_edges.sql ═══'
\i migrations/v149_evidence_graph_nodes_edges.sql
\echo '═══ 156. v150_seasons_yield_nonnegative_check.sql ═══'
\i migrations/v150_seasons_yield_nonnegative_check.sql
\echo '═══ 157. v151_learning_source_lineage.sql ═══'
\i migrations/v151_learning_source_lineage.sql
\echo '═══ 158. v152_deprecate_recommendation_feedback.sql ═══'
\i migrations/v152_deprecate_recommendation_feedback.sql
\echo '═══ 159. v153_crop_stress_memory_store.sql ═══'
\i migrations/v153_crop_stress_memory_store.sql
\echo '═══ 160. v154_raster_product_identity_batch_leases.sql ═══'
\i migrations/v154_raster_product_identity_batch_leases.sql
\echo '═══ 161. v155_soil_observations_profiles.sql ═══'
\i migrations/v155_soil_observations_profiles.sql
\echo '═══ 162. v156_durable_soil_lab_workflow.sql ═══'
\i migrations/v156_durable_soil_lab_workflow.sql
\echo '═══ 163. v157_soil_projection_jobs_reconciliation.sql ═══'
\i migrations/v157_soil_projection_jobs_reconciliation.sql
\echo '═══ 164. v158_soil_projection_observability.sql ═══'
\i migrations/v158_soil_projection_observability.sql
\echo '═══ 165. v159_soil_observation_supersession_current_pointer.sql ═══'
\i migrations/v159_soil_observation_supersession_current_pointer.sql
\echo '═══ 166. v160_soil_lab_publication_lineage.sql ═══'
\i migrations/v160_soil_lab_publication_lineage.sql
\echo '═══ 167. v161_soil_p1_products.sql ═══'
\i migrations/v161_soil_p1_products.sql
\echo '═══ 168. v162_soil_p2_spatial_products.sql ═══'
\i migrations/v162_soil_p2_spatial_products.sql
\echo '═══ 169. v163_soil_p3_assessment_products.sql ═══'
\i migrations/v163_soil_p3_assessment_products.sql
\echo '═══ 170. v164_soil_p4_closed_loop.sql ═══'
\i migrations/v164_soil_p4_closed_loop.sql
\echo '═══ 171. v165_soil_p5_validation_calibration_certification.sql ═══'
\i migrations/v165_soil_p5_validation_calibration_certification.sql
\echo '═══ 172. v166_soil_p6_runtime_certification.sql ═══'
\i migrations/v166_soil_p6_runtime_certification.sql
\echo '═══ 173. v167_mpc_content_digest_lineage.sql ═══'
\i migrations/v167_mpc_content_digest_lineage.sql
\echo '═══ 174. v168_irrigation_engineering_foundation.sql ═══'
\i migrations/v168_irrigation_engineering_foundation.sql
\echo '═══ 175. v169_canonical_root_zone_hydraulic_profile.sql ═══'
\i migrations/v169_canonical_root_zone_hydraulic_profile.sql
\echo '═══ 176. v170_water_source_well_digital_twin.sql ═══'
\i migrations/v170_water_source_well_digital_twin.sql
\echo '═══ 177. v171_pump_hydraulic_network_capability.sql ═══'
\i migrations/v171_pump_hydraulic_network_capability.sql
\echo '═══ 178. v172_irrigation_machine_capability.sql ═══'
\i migrations/v172_irrigation_machine_capability.sql
\echo '═══ 179. v173_sprinkler_runoff_capability.sql ═══'
\i migrations/v173_sprinkler_runoff_capability.sql
\echo '═══ 180. v174_energy_agricultural_microgrid_capability.sql ═══'
\i migrations/v174_energy_agricultural_microgrid_capability.sql
\echo '═══ 181. v175_unified_irrigation_capability_graph.sql ═══'
\i migrations/v175_unified_irrigation_capability_graph.sql
\echo '═══ 182. v176_controller_edge_adapter_framework.sql ═══'
\i migrations/v176_controller_edge_adapter_framework.sql
\echo '═══ 183. v177_irrigation_commissioning_certification.sql ═══'
\i migrations/v177_irrigation_commissioning_certification.sql
\echo '═══ 184. v178_canonical_as_applied_irrigation_truth.sql ═══'
\i migrations/v178_canonical_as_applied_irrigation_truth.sql
\echo '═══ 185. v179_hourly_energy_aware_irrigation_mpc.sql ═══'
\i migrations/v179_hourly_energy_aware_irrigation_mpc.sql
\echo '═══ 186. v180_governed_vri_prescription.sql ═══'
\i migrations/v180_governed_vri_prescription.sql
\echo '═══ 187. v181_irrigation_closed_loop_learning_production_certification.sql ═══'
\i migrations/v181_irrigation_closed_loop_learning_production_certification.sql
\echo '═══ 188. v182_decision_content_lineage_and_secret_hardening.sql ═══'
\i migrations/v182_decision_content_lineage_and_secret_hardening.sql
\echo '═══ 189. v183_decision_lineage_integrity_hardening.sql ═══'
\i migrations/v183_decision_lineage_integrity_hardening.sql
\echo '═══ 190. v184_irrigation_closed_loop_runtime_reconciliation.sql ═══'
\i migrations/v184_irrigation_closed_loop_runtime_reconciliation.sql
\echo '═══ 191. v185_vendor_neutral_irrigation_engineering_workspace.sql ═══'
\i migrations/v185_vendor_neutral_irrigation_engineering_workspace.sql
\echo '═══ 192. v186_irrx1_digital_commissioning_runtime.sql ═══'
\i migrations/v186_irrx1_digital_commissioning_runtime.sql
\echo '═══ 193. v187_irrx1_manual_execution_lifecycle.sql ═══'
\i migrations/v187_irrx1_manual_execution_lifecycle.sql
\echo '═══ 194. v188_irrx1_verified_manual_as_applied_ledger_bridge.sql ═══'
\i migrations/v188_irrx1_verified_manual_as_applied_ledger_bridge.sql
\echo '═══ 195. v189_irrx1_pcert_manual_execution_db_invariants.sql ═══'
\i migrations/v189_irrx1_pcert_manual_execution_db_invariants.sql
\echo '═══ 196. v190_irrx1_authoritative_recommendation_provenance_lock.sql ═══'
\i migrations/v190_irrx1_authoritative_recommendation_provenance_lock.sql
\echo '═══ 197. v191_rs_signal_anomalies_store.sql ═══'
\i migrations/v191_rs_signal_anomalies_store.sql

\echo '═══ 198. v192_fii_rls_write_fail_closed.sql ═══'
\i migrations/v192_fii_rls_write_fail_closed.sql
\echo '═══ 199. v193_prescriptions_season_context_expand.sql ═══'
\i migrations/v193_prescriptions_season_context_expand.sql
\echo '═══ 200. v194_fii_chemical_chain_rls_fail_closed.sql ═══'
\i migrations/v194_fii_chemical_chain_rls_fail_closed.sql
\echo '═══ 201. v195_irrigation_capacity_reservation_core.sql ═══'
\i migrations/v195_irrigation_capacity_reservation_core.sql
\echo '═══ 202. v196_irrigation_target_binding.sql ═══'
\i migrations/v196_irrigation_target_binding.sql
\echo '═══ 203. v197_external_submissions_ingest.sql ═══'
\i migrations/v197_external_submissions_ingest.sql
\echo '═══ 204. v198_external_ingest_sources.sql ═══'
\i migrations/v198_external_ingest_sources.sql
\echo '═══ 205. v199_external_field_observations.sql ═══'
\i migrations/v199_external_field_observations.sql
\echo '═══ 206. v200_admin_boundaries.sql ═══'
\i migrations/v200_admin_boundaries.sql
\echo '═══ 207. v201_season_records.sql ═══'
\i migrations/v201_season_records.sql
\echo '═══ 208. v202_season_draft_key.sql ═══'
\i migrations/v202_season_draft_key.sql
\echo '═══ 209. v203_season_sowing_in_observed_range.sql ═══'
\i migrations/v203_season_sowing_in_observed_range.sql
\echo '═══ 210. v204_field_forms.sql ═══'
\i migrations/v204_field_forms.sql

\echo '═══ 211. v205_irrigation_reservation_runtime_hardening.sql ═══'
\i migrations/v205_irrigation_reservation_runtime_hardening.sql
\echo '═══ 212. v207_historical_season_simulation_bridge.sql ═══'
\i migrations/v207_historical_season_simulation_bridge.sql
\echo '═══ 213. v208_seasons_sim_run_lineage.sql ═══'
\i migrations/v208_seasons_sim_run_lineage.sql
\echo '═══ 214. v209_historical_weather_sor.sql ═══'
\i migrations/v209_historical_weather_sor.sql
\echo '═══ 215. v210_erp_reconciliation_ledger.sql ═══'
\i migrations/v210_erp_reconciliation_ledger.sql
\echo '═══ 216. v211_simple_farm_book.sql ═══'
\i migrations/v211_simple_farm_book.sql
\echo '═══ 217. v212_farm_book_one_reversal_index.sql ═══'
\i migrations/v212_farm_book_one_reversal_index.sql
\echo '═══ 218. v213_backfill_runs_single_scene.sql ═══'
\i migrations/v213_backfill_runs_single_scene.sql
\echo '═══ 219. v214_field_irrigation_source_assignments.sql ═══'
\i migrations/v214_field_irrigation_source_assignments.sql
\echo '═══ 220. v215_yield_map_ingestion.sql ═══'
\i migrations/v215_yield_map_ingestion.sql
\echo '═══ 221. v216_machinery_export.sql ═══'
\i migrations/v216_machinery_export.sql
\echo '═══ 222. v224_canonical_phenology_state.sql ═══'
\i migrations/v224_canonical_phenology_state.sql
\echo '═══ 223. v225_canonical_salinity_state.sql ═══'
\i migrations/v225_canonical_salinity_state.sql
\echo '═══ 224. v226_canonical_nutrient_ledger.sql ═══'
\i migrations/v226_canonical_nutrient_ledger.sql
\echo '═══ 225. v227_decision_learning_runtime.sql ═══'
\i migrations/v227_decision_learning_runtime.sql
\echo '═══ 226. v228_worker_claim_lease.sql ═══'
\i migrations/v228_worker_claim_lease.sql
\echo '═══ 227. v229_market_mcp_schema.sql ═══'
\i migrations/v229_market_mcp_schema.sql
\echo '═══ 228. v230_drawing_features.sql ═══'
\i migrations/v230_drawing_features.sql
\echo '═══ 229. v231_soil_reconciliation_deferrals.sql ═══'
\i migrations/v231_soil_reconciliation_deferrals.sql
\echo '═══ 230. v233_event_outbox_claim_lease.sql ═══'
\i migrations/v233_event_outbox_claim_lease.sql
\echo '═══ 231. v234_learning_agronomic_review.sql ═══'
\i migrations/v234_learning_agronomic_review.sql
\echo '═══ 232. v235_decision_chain_correlation.sql ═══'
\i migrations/v235_decision_chain_correlation.sql
\echo '═══ 233. v236_raster_follow_up_requests.sql ═══'
\i migrations/v236_raster_follow_up_requests.sql
\echo '═══ 234. v237_tenant_isolation_hardening.sql ═══'
\i migrations/v237_tenant_isolation_hardening.sql
\echo '═══ 235. v238_actuator_delivery_state.sql ═══'
\i migrations/v238_actuator_delivery_state.sql
\echo '═══ 236. v241_edge_idempotency_tenant_scoped.sql ═══'
\i migrations/v241_edge_idempotency_tenant_scoped.sql
\echo '═══ 237. v239_detection_provenance.sql ═══'
\i migrations/v239_detection_provenance.sql
\echo '═══ 238. v243_field_task_satellite_sources.sql ═══'
\i migrations/v243_field_task_satellite_sources.sql
\echo '═══ 239. v244_field_task_terrain_sources.sql ═══'
\i migrations/v244_field_task_terrain_sources.sql
\echo '═══ 240. v245_farm_book_task_link.sql ═══'
\i migrations/v245_farm_book_task_link.sql
\echo '═══ 241. v246_scouting_pin_inspection_task.sql ═══'
\i migrations/v246_scouting_pin_inspection_task.sql
\echo '═══ 242. v247_farm_operations_task_link.sql ═══'
\i migrations/v247_farm_operations_task_link.sql
\echo '═══ 243. v255_soil_sampling_origin.sql ═══'
\i migrations/v255_soil_sampling_origin.sql
\echo '═══ 244. v257_scouting_pin_location_photo.sql ═══'
\i migrations/v257_scouting_pin_location_photo.sql
\echo '═══ 245. v258_lab_water_revisions.sql ═══'
\i migrations/v258_lab_water_revisions.sql
\echo '═══ 246. v259_yield_map_observed_zero.sql ═══'
\i migrations/v259_yield_map_observed_zero.sql
\echo '═══ 247. v260_scout_photo_evidence.sql ═══'
\i migrations/v260_scout_photo_evidence.sql
\echo '═══ 248. v261_field_tasks_reference_fields.sql ═══'
\i migrations/v261_field_tasks_reference_fields.sql
\echo '═══ 249. v262_scout_photo_season_link_events.sql ═══'
\i migrations/v262_scout_photo_season_link_events.sql
\echo '═══ 250. v263_scout_photo_field_access_grants.sql ═══'
\i migrations/v263_scout_photo_field_access_grants.sql
\echo '═══ 251. v264_scout_photo_grant_admin_audit.sql ═══'
\i migrations/v264_scout_photo_grant_admin_audit.sql
\echo '═══ 252. v265_scout_photo_grant_audit_enforcement.sql ═══'
\i migrations/v265_scout_photo_grant_audit_enforcement.sql
\echo '═══ 253. v266_scout_photo_detection_link_events.sql ═══'
\i migrations/v266_scout_photo_detection_link_events.sql
\echo '═══ 254. v267_scout_photo_lab_sample_links.sql ═══'
\i migrations/v267_scout_photo_lab_sample_links.sql
\echo '═══ 255. v268_scout_photo_human_review.sql ═══'
\i migrations/v268_scout_photo_human_review.sql
\echo '═══ 256. v269_scout_plant_tissue_chain.sql ═══'
\i migrations/v269_scout_plant_tissue_chain.sql
\echo '═══ 257. v270_scout_specialist_credential_attestations.sql ═══'
\i migrations/v270_scout_specialist_credential_attestations.sql
\echo '═══ 258. v271_scout_treatment_review_events.sql ═══'
\i migrations/v271_scout_treatment_review_events.sql
\echo '═══ 259. v272_scout_photo_retention_governance.sql ═══'
\i migrations/v272_scout_photo_retention_governance.sql
\echo '═══ 260. v273_soil_sampling_plan_copies.sql ═══'
\i migrations/v273_soil_sampling_plan_copies.sql
\echo '═══ 261. v274_inspection_evidence_versions.sql ═══'
\i migrations/v274_inspection_evidence_versions.sql
\echo '═══ 262. v275_inspection_handoffs.sql ═══'
\i migrations/v275_inspection_handoffs.sql
\echo '═══ 263. v276_task_cost_trace.sql ═══'
\i migrations/v276_task_cost_trace.sql
\echo '═══ 264. v277_inspection_close_gate.sql ═══'
\i migrations/v277_inspection_close_gate.sql
\echo '═══ 265. v278_harvest_custody_integrity.sql ═══'
\i migrations/v278_harvest_custody_integrity.sql
\echo '═══ 266. v279_water_ledger_et0_rain_provenance.sql ═══'
\i migrations/v279_water_ledger_et0_rain_provenance.sql
\echo '═══ 267. v280_water_ledger_irrigation_report.sql ═══'
\i migrations/v280_water_ledger_irrigation_report.sql
\echo '═══ 268. v281_farm_ledger_season_reference.sql ═══'
\i migrations/v281_farm_ledger_season_reference.sql
\echo '═══ 269. v282_field_task_scouting_anomaly.sql ═══'
\i migrations/v282_field_task_scouting_anomaly.sql
\echo '═══ 270. v283_ndvi_timeseries_seed_purge.sql ═══'
\i migrations/v283_ndvi_timeseries_seed_purge.sql
\echo '═══ 271. v284_water_ledger_irrigation_source.sql ═══'
\i migrations/v284_water_ledger_irrigation_source.sql
\echo '═══ 272. v285_water_ledger_rain_source_reanalysis.sql ═══'
\i migrations/v285_water_ledger_rain_source_reanalysis.sql
\echo '═══ 273. v286_canonical_observations.sql ═══'
\i migrations/v286_canonical_observations.sql
\echo '═══ 274. v287_farm_access_grants.sql ═══'
\i migrations/v287_farm_access_grants.sql
\echo '═══ 275. v288_model_promotion_terminal_state.sql ═══'
\i migrations/v288_model_promotion_terminal_state.sql
\echo '═══ 276. v289_scouting_verification_bridge.sql ═══'
\i migrations/v289_scouting_verification_bridge.sql
\echo '═══ 277. v290_scouting_verification_initial_state.sql ═══'
\i migrations/v290_scouting_verification_initial_state.sql
\echo '═══ 278. v291_scouting_task_page_index.sql ═══'
\i migrations/v291_scouting_task_page_index.sql
\echo '═══ 279. v292_inspection_equipment_evidence.sql ═══'
\i migrations/v292_inspection_equipment_evidence.sql
\echo '═══ 280. v293_aquifer_budget_authority.sql ═══'
\i migrations/v293_aquifer_budget_authority.sql
\echo '═══ 281. v294_denial_read_index_and_season_ledger_guard.sql ═══'
\i migrations/v294_denial_read_index_and_season_ledger_guard.sql
\echo '═══ 282. v295_inspection_maintenance_reference.sql ═══'
\i migrations/v295_inspection_maintenance_reference.sql
\echo '═══ 283. v296_aquifer_budget_approver_authority.sql ═══'
\i migrations/v296_aquifer_budget_approver_authority.sql
\echo '═══ 284. v297_hydraulic_source_node_water_source.sql ═══'
\i migrations/v297_hydraulic_source_node_water_source.sql
\echo '═══ 285. v298_aquifer_reservation_settlement_guard.sql ═══'
\i migrations/v298_aquifer_reservation_settlement_guard.sql
\echo '═══ 286. v304_water_ledger_rain_provenance.sql ═══'
\i migrations/v304_water_ledger_rain_provenance.sql
\echo '═══ 287. v299_backfill_cdse_retry.sql ═══'
\i migrations/v299_backfill_cdse_retry.sql
\echo '═══ 288. v300_irrigation_commissioning_owner_ids.sql ═══'
\i migrations/v300_irrigation_commissioning_owner_ids.sql
\echo '═══ 289. v301_calibration_evidence_review_boundary.sql ═══'
\i migrations/v301_calibration_evidence_review_boundary.sql
\echo '═══ 290. v302_irrigation_raw_calibration_activation.sql ═══'
\i migrations/v302_irrigation_raw_calibration_activation.sql
\echo '═══ 291. v303_stress_cohort_calibration_review.sql ═══'
\i migrations/v303_stress_cohort_calibration_review.sql
\echo '═══ 292. v305_advisor_scouting_drafts.sql ═══'
\i migrations/v305_advisor_scouting_drafts.sql
\echo '═══ 293. v306_scouting_draft_replay_receipts.sql ═══'
\i migrations/v306_scouting_draft_replay_receipts.sql
\echo '═══ 294. v307_r27_owner_write_functions.sql ═══'
\i migrations/v307_r27_owner_write_functions.sql
\echo '═══ 295. v310_staging_ownership_sync.sql ═══'
\i migrations/v310_staging_ownership_sync.sql
\echo '═══ 296. v311_imagery_tracking_snapshot.sql ═══'
\i migrations/v311_imagery_tracking_snapshot.sql
\echo '═══ 297. v312_water_quality_sample_ions.sql ═══'
\i migrations/v312_water_quality_sample_ions.sql
\echo '═══ 298. v313_notification_delivery_claims.sql ═══'
\i migrations/v313_notification_delivery_claims.sql
\echo '═══ 299. v314_auth_audit_log.sql ═══'
\i migrations/v314_auth_audit_log.sql
\echo '═══ 300. v315_field_task_event_outbox.sql ═══'
\i migrations/v315_field_task_event_outbox.sql
\echo '═══ 301. v317_user_specialty_grants.sql ═══'
\i migrations/v317_user_specialty_grants.sql
\echo '═══ 302. v318_event_identity_and_trace_threads.sql ═══'
\i migrations/v318_event_identity_and_trace_threads.sql
\echo '═══ 303. v319_activity_lifecycle.sql ═══'
\i migrations/v319_activity_lifecycle.sql
\echo '═══ 304. v320_corrective_findings_assets_as_built.sql ═══'
\i migrations/v320_corrective_findings_assets_as_built.sql
\echo '═══ 305. v309_weather_registration_per_tenant.sql ═══'
\i migrations/v309_weather_registration_per_tenant.sql
\echo '═══ 306. v316_automatic_as_applied_producer.sql ═══'
\i migrations/v316_automatic_as_applied_producer.sql
\echo '═══ 307. v321_valve_flow_and_field_soak_records.sql ═══'
\i migrations/v321_valve_flow_and_field_soak_records.sql
\echo '═══ 308. v330_season_learning_refresh.sql ═══'
\i migrations/v330_season_learning_refresh.sql
\echo '═══ 309. v331_harvest_reconciliation.sql ═══'
\i migrations/v331_harvest_reconciliation.sql
\echo '═══ 310. v332_harvest_outcome_links.sql ═══'
\i migrations/v332_harvest_outcome_links.sql
\echo '═══ 311. v333_harvest_farm_snapshot.sql ═══'
\i migrations/v333_harvest_farm_snapshot.sql
\echo '═══ 312. v334_as_applied_evidence_append_only.sql ═══'
\i migrations/v334_as_applied_evidence_append_only.sql
\echo '═══ 313. v335_as_applied_run_openings.sql ═══'
\i migrations/v335_as_applied_run_openings.sql
\echo '═══ 314. v336_drone_quality_records.sql ═══'
\i migrations/v336_drone_quality_records.sql
\echo '═══ 315. v337_device_measurement_identity.sql ═══'
\i migrations/v337_device_measurement_identity.sql
\echo '═══ 316. v338_automation_rule_time_basis.sql ═══'
\i migrations/v338_automation_rule_time_basis.sql
\echo '═══ 317. v339_weather_overlay_evidence.sql ═══'
\i migrations/v339_weather_overlay_evidence.sql
\echo '═══ 318. v341_station_pm_product.sql ═══'
\i migrations/v341_station_pm_product.sql
\echo '═══ 319. v342_ml_owner_commands.sql ═══'
\i migrations/v342_ml_owner_commands.sql
\echo '═══ 320. v343_weather_owner_commands.sql ═══'
\i migrations/v343_weather_owner_commands.sql
\echo '═══ 321. v344_farm_ledger_commands.sql ═══'
\i migrations/v344_farm_ledger_commands.sql
\echo '═══ 322. v345_erp_owner_commands.sql ═══'
\i migrations/v345_erp_owner_commands.sql
\echo '═══ 323. v346_device_owner_commands.sql ═══'
\i migrations/v346_device_owner_commands.sql
\echo '═══ 324. v347_field_lifecycle_season_identity.sql ═══'
\i migrations/v347_field_lifecycle_season_identity.sql
\echo '═══ 325. v348_field_measurement_events.sql ═══'
\i migrations/v348_field_measurement_events.sql
\echo '═══ 326. v349_weather_overlay_evidence.sql ═══'
\i migrations/v349_weather_overlay_evidence.sql
\echo '═══ 327. v350_extension_events.sql ═══'
\i migrations/v350_extension_events.sql
\echo '═══ 328. v351_nursery_events.sql ═══'
\i migrations/v351_nursery_events.sql
\echo '═══ 329. v352_shared_battery_reservation_ledger.sql ═══'
\i migrations/v352_shared_battery_reservation_ledger.sql
\echo '═══ 330. v353_inventory_batch_hold.sql ═══'
\i migrations/v353_inventory_batch_hold.sql
\echo '═══ 331. v354_inventory_assurance.sql ═══'
\i migrations/v354_inventory_assurance.sql
\echo '═══ 332. v355_alert_investigations.sql ═══'
\i migrations/v355_alert_investigations.sql
\echo '═══ 333. v356_device_telemetry_batch.sql ═══'
\i migrations/v356_device_telemetry_batch.sql
\echo '═══ 334. v357_farm_commercial_records.sql ═══'
\i migrations/v357_farm_commercial_records.sql
\echo '═══ 335. v358_alert_hazards.sql ═══'
\i migrations/v358_alert_hazards.sql
\echo '═══ 336. v359_scout_incident_media.sql ═══'
\i migrations/v359_scout_incident_media.sql
\echo '═══ 337. v360_inventory_lab_artifacts.sql ═══'
\i migrations/v360_inventory_lab_artifacts.sql
\echo '═══ 338. v240_converge_first_pass_schema.sql ═══'
\i migrations/v240_converge_first_pass_schema.sql
\echo '═══ 339. v206_rls_final_hardening.sql ═══'
\i migrations/v206_rls_final_hardening.sql
