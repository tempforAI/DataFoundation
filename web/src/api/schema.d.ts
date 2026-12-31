// 由 gen-api 生成,勿手改。输入 src/api/openapi.json 的 SHA-256:1d86d745ab1bbcbcde61f19d7b94aa52a267a152de79d047557edf94c1461fa6
export interface paths {
    "/api/v1/action-runs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Runs */
        get: operations["list_runs_api_v1_action_runs_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/action-runs/{id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Run */
        get: operations["get_run_api_v1_action_runs__id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/action-runs/{id}/cancel": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Cancel Action */
        post: operations["cancel_action_api_v1_action_runs__id__cancel_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/action-runs/{id}/execute": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Execute Action */
        post: operations["execute_action_api_v1_action_runs__id__execute_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/actions": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Actions */
        get: operations["list_actions_api_v1_actions_get"];
        put?: never;
        /** Create Action */
        post: operations["create_action_api_v1_actions_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/actions/{id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Action */
        get: operations["get_action_api_v1_actions__id__get"];
        /** Update Action */
        put: operations["update_action_api_v1_actions__id__put"];
        post?: never;
        /** Delete Action */
        delete: operations["delete_action_api_v1_actions__id__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/actions/{id}/preview": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Preview Action */
        post: operations["preview_action_api_v1_actions__id__preview_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/ai/connect/api-spec": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Create Api Draft */
        post: operations["create_api_draft_api_v1_ai_connect_api_spec_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/ai/connect/api-spec/try": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Try Api Draft */
        post: operations["try_api_draft_api_v1_ai_connect_api_spec_try_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/ai/drafts/{id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Draft */
        get: operations["get_draft_api_v1_ai_drafts__id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/ai/settings": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Settings */
        get: operations["get_settings_api_v1_ai_settings_get"];
        /** Put Settings */
        put: operations["put_settings_api_v1_ai_settings_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/ai/usage": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Usage */
        get: operations["get_usage_api_v1_ai_usage_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/audit/access": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Access List */
        get: operations["access_list_api_v1_audit_access_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/audit/access/{id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Access Detail */
        get: operations["access_detail_api_v1_audit_access__id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/audit/exports": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Export Audit */
        post: operations["export_audit_api_v1_audit_exports_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/audit/integrity": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Integrity */
        get: operations["integrity_api_v1_audit_integrity_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/audit/operations": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Operation List */
        get: operations["operation_list_api_v1_audit_operations_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/catalog/datasets/{name}/ai-describe": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Enqueue Catalog */
        post: operations["enqueue_catalog_api_v1_catalog_datasets__name__ai_describe_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/catalog/search": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Search Catalog */
        get: operations["search_catalog_api_v1_catalog_search_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/catalog/suggestions": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Suggestions */
        get: operations["list_suggestions_api_v1_catalog_suggestions_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/catalog/suggestions/decide": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Decide Batch */
        post: operations["decide_batch_api_v1_catalog_suggestions_decide_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/catalog/suggestions/{id}/accept": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Accept Suggestion */
        post: operations["accept_suggestion_api_v1_catalog_suggestions__id__accept_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/catalog/suggestions/{id}/reject": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Reject Suggestion */
        post: operations["reject_suggestion_api_v1_catalog_suggestions__id__reject_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/catalog/tree": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Catalog Tree */
        get: operations["catalog_tree_api_v1_catalog_tree_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/datasets": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Datasets */
        get: operations["list_datasets_api_v1_datasets_get"];
        put?: never;
        /** Register Dataset */
        post: operations["register_dataset_api_v1_datasets_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/datasets/{id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Dataset */
        get: operations["get_dataset_api_v1_datasets__id__get"];
        put?: never;
        post?: never;
        /** Delete Dataset */
        delete: operations["delete_dataset_api_v1_datasets__id__delete"];
        options?: never;
        head?: never;
        /** Patch Dataset */
        patch: operations["patch_dataset_api_v1_datasets__id__patch"];
        trace?: never;
    };
    "/api/v1/datasets/{id}/columns": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        /** Update Columns */
        patch: operations["update_columns_api_v1_datasets__id__columns_patch"];
        trace?: never;
    };
    "/api/v1/datasets/{id}/refresh": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Refresh Dataset */
        post: operations["refresh_dataset_api_v1_datasets__id__refresh_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/exports": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Exports */
        get: operations["list_exports_api_v1_exports_get"];
        put?: never;
        /** Submit */
        post: operations["submit_api_v1_exports_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/exports/{export_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Export Detail */
        get: operations["export_detail_api_v1_exports__export_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/exports/{export_id}/download": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Download */
        get: operations["download_api_v1_exports__export_id__download_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/exports/{export_id}/download-link": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Download Link */
        post: operations["download_link_api_v1_exports__export_id__download_link_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/feature-grants": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Feature List */
        get: operations["feature_list_api_v1_feature_grants_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/feature-grants/{role_key}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Feature Set */
        put: operations["feature_set_api_v1_feature_grants__role_key__put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/file-versions/{id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** View */
        get: operations["view_api_v1_file_versions__id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/file-versions/{id}/land": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Land */
        post: operations["land_api_v1_file_versions__id__land_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/file-versions/{id}/reparse": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Reparse */
        post: operations["reparse_api_v1_file_versions__id__reparse_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/grants": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Grants */
        get: operations["grants_api_v1_grants_get"];
        put?: never;
        /** Grant Create */
        post: operations["grant_create_api_v1_grants_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/grants/{grant_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Grant Get */
        get: operations["grant_get_api_v1_grants__grant_id__get"];
        /** Grant Update */
        put: operations["grant_update_api_v1_grants__grant_id__put"];
        post?: never;
        /** Grant Delete */
        delete: operations["grant_delete_api_v1_grants__grant_id__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/jobs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Jobs */
        get: operations["jobs_api_v1_jobs_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/jobs/{id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Job Detail */
        get: operations["job_detail_api_v1_jobs__id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/jobs/{id}/cancel": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Cancel Job */
        post: operations["cancel_job_api_v1_jobs__id__cancel_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/lineage/graph": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Graph */
        get: operations["graph_api_v1_lineage_graph_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/master-syncs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Master Sync List */
        get: operations["master_sync_list_api_v1_master_syncs_get"];
        put?: never;
        /** Master Sync Create */
        post: operations["master_sync_create_api_v1_master_syncs_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/master-syncs/capabilities": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Master Sync Capabilities */
        get: operations["master_sync_capabilities_api_v1_master_syncs_capabilities_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/master-syncs/{mapping_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Master Sync Get */
        get: operations["master_sync_get_api_v1_master_syncs__mapping_id__get"];
        /** Master Sync Update */
        put: operations["master_sync_update_api_v1_master_syncs__mapping_id__put"];
        post?: never;
        /** Master Sync Delete */
        delete: operations["master_sync_delete_api_v1_master_syncs__mapping_id__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/master-syncs/{mapping_id}/run": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Master Sync Run */
        post: operations["master_sync_run_api_v1_master_syncs__mapping_id__run_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/master-syncs/{mapping_id}/runs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Master Sync Runs */
        get: operations["master_sync_runs_api_v1_master_syncs__mapping_id__runs_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/master-syncs/{mapping_id}/runs/{run_id}/problems.csv": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Master Sync Problems */
        get: operations["master_sync_problems_api_v1_master_syncs__mapping_id__runs__run_id__problems_csv_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/me": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Me */
        get: operations["get_me_api_v1_me_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/me/permissions": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Self Permissions */
        get: operations["self_permissions_api_v1_me_permissions_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/me/permissions/explain": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Self Explain */
        post: operations["self_explain_api_v1_me_permissions_explain_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/notifications": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Notifications */
        get: operations["notifications_api_v1_notifications_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/notifications/read": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Mark Read */
        post: operations["mark_read_api_v1_notifications_read_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/permission-catalog": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Catalog */
        get: operations["catalog_api_v1_permission_catalog_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/policy/explain": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Policy Explain */
        post: operations["policy_explain_api_v1_policy_explain_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/queries": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Execute Query */
        post: operations["execute_query_api_v1_queries_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/queries/history": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Query History */
        get: operations["query_history_api_v1_queries_history_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/queries/{query_id}/cancel": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Cancel Query */
        post: operations["cancel_query_api_v1_queries__query_id__cancel_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/settings/limits": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Limits */
        get: operations["get_limits_api_v1_settings_limits_get"];
        /** Put Limits */
        put: operations["put_limits_api_v1_settings_limits_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/settings/usage": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Usage */
        get: operations["usage_api_v1_settings_usage_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Sources */
        get: operations["list_sources_api_v1_sources_get"];
        put?: never;
        /** Create Source */
        post: operations["create_source_api_v1_sources_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/summary": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Source Summary */
        get: operations["source_summary_api_v1_sources_summary_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/test": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Test Draft Source */
        post: operations["test_draft_source_api_v1_sources_test_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/{id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Source */
        get: operations["get_source_api_v1_sources__id__get"];
        put?: never;
        post?: never;
        /** Delete Source */
        delete: operations["delete_source_api_v1_sources__id__delete"];
        options?: never;
        head?: never;
        /** Patch Source */
        patch: operations["patch_source_api_v1_sources__id__patch"];
        trace?: never;
    };
    "/api/v1/sources/{id}/disable": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Disable Source */
        post: operations["disable_source_api_v1_sources__id__disable_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/{id}/discover": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Discover Source */
        post: operations["discover_source_api_v1_sources__id__discover_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/{id}/enable": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Enable Source */
        post: operations["enable_source_api_v1_sources__id__enable_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/{id}/files": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Upload */
        post: operations["upload_api_v1_sources__id__files_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/{id}/impact": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Source Impact */
        get: operations["source_impact_api_v1_sources__id__impact_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/{id}/objects": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Objects */
        get: operations["objects_api_v1_sources__id__objects_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/{id}/objects/{object_id}/sample": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Sample */
        get: operations["sample_api_v1_sources__id__objects__object_id__sample_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/sources/{id}/test": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Test Saved Source */
        post: operations["test_saved_source_api_v1_sources__id__test_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/system/connection": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Connection */
        get: operations["connection_api_v1_system_connection_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/user-attributes": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Attribute List */
        get: operations["attribute_list_api_v1_user_attributes_get"];
        put?: never;
        /** Attribute Create */
        post: operations["attribute_create_api_v1_user_attributes_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/user-attributes/{aid}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        post?: never;
        /** Attribute Delete */
        delete: operations["attribute_delete_api_v1_user_attributes__aid__delete"];
        options?: never;
        head?: never;
        /** Attribute Update */
        patch: operations["attribute_update_api_v1_user_attributes__aid__patch"];
        trace?: never;
    };
    "/api/v1/user-attributes/{aid}/import": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Attribute Import */
        post: operations["attribute_import_api_v1_user_attributes__aid__import_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/user-attributes/{aid}/values": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Attribute Values */
        get: operations["attribute_values_api_v1_user_attributes__aid__values_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/user-attributes/{aid}/values/{user_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Attribute Value Set */
        put: operations["attribute_value_set_api_v1_user_attributes__aid__values__user_id__put"];
        post?: never;
        /** Attribute Value Delete */
        delete: operations["attribute_value_delete_api_v1_user_attributes__aid__values__user_id__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
}
export type webhooks = Record<string, never>;
export interface components {
    schemas: {
        /** AcceptBody */
        AcceptBody: {
            /** Value */
            value?: unknown;
        };
        /** AccessDetail */
        AccessDetail: {
            /** Agent Key */
            agent_key: string;
            /** Agent Tool */
            agent_tool: string;
            /** Agent Trial */
            agent_trial: boolean | null;
            /** Agent Turn Id */
            agent_turn_id: string | null;
            /** Agent Version */
            agent_version: number | null;
            /** Authz Version */
            authz_version: number | null;
            /** Cache Hit */
            cache_hit: boolean;
            /** Channel */
            channel: string;
            /** Client Ip */
            client_ip: string | null;
            /** Columns */
            columns: {
                [key: string]: string;
            }[];
            /** Datasets */
            datasets: {
                [key: string]: string;
            }[];
            /** Duration Ms */
            duration_ms: number;
            /** Error Code */
            error_code: string;
            /** Grants */
            grants: string[];
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Inherit */
            inherit: {
                [key: string]: string | number;
            }[];
            /** Metrics */
            metrics: string[];
            /**
             * Occurred At
             * Format: date-time
             */
            occurred_at: string;
            /** Origin */
            origin: string;
            /** Policy Version */
            policy_version: number | null;
            principal: components["schemas"]["ActorView"];
            /** Purpose */
            purpose: string;
            /**
             * Request Id
             * Format: uuid
             */
            request_id: string;
            /** Result Refs */
            result_refs: string[];
            /** Rewritten Hash */
            rewritten_hash: string;
            /** Row Filters */
            row_filters: {
                [key: string]: string;
            }[];
            /** Rows Returned */
            rows_returned: number;
            /** Sql Hash */
            sql_hash: string;
            /** Sql Text */
            sql_text: string;
            /** Status */
            status: string;
            /** Truncated */
            truncated: boolean;
        };
        /** AccessExport */
        AccessExport: {
            filters: components["schemas"]["AccessFilters"];
            /**
             * Format
             * @enum {string}
             */
            format: "csv" | "xlsx";
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            kind: "access";
        };
        /** AccessFilters */
        AccessFilters: {
            /** Channel */
            channel?: string | null;
            /** Dataset Id */
            dataset_id?: string | null;
            /** Error Code */
            error_code?: string | null;
            /**
             * From
             * Format: date-time
             */
            from: string;
            /** Origin */
            origin?: string | null;
            /** Principal Id */
            principal_id?: string | null;
            /** Principal Kind */
            principal_kind?: string | null;
            /** Request Id */
            request_id?: string | null;
            /** Status */
            status?: string | null;
            /**
             * To
             * Format: date-time
             */
            to: string;
            /** Turn Id */
            turn_id?: string | null;
        };
        /** AccessLogEntry */
        AccessLogEntry: {
            /** Agent Turn Id */
            agent_turn_id: string | null;
            /** Channel */
            channel: string;
            /** Datasets */
            datasets: {
                [key: string]: string;
            }[];
            /** Duration Ms */
            duration_ms: number;
            /** Error Code */
            error_code: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Occurred At
             * Format: date-time
             */
            occurred_at: string;
            /** Origin */
            origin: string;
            principal: components["schemas"]["ActorView"];
            /** Purpose */
            purpose: string;
            /**
             * Request Id
             * Format: uuid
             */
            request_id: string;
            /** Rows Returned */
            rows_returned: number;
            /** Status */
            status: string;
            /** Truncated */
            truncated: boolean;
        };
        /** AccessPage */
        AccessPage: {
            /** Items */
            items: components["schemas"]["AccessLogEntry"][];
            /** Total */
            total: number;
        };
        /** ActionOut */
        ActionOut: {
            /** Agent Enabled */
            agent_enabled: boolean;
            /** Confirm Template */
            confirm_template: string;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Description */
            description: string;
            /** Enable Ready */
            enable_ready: boolean | null;
            /** Enabled */
            enabled: boolean;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Idempotency Key Template */
            idempotency_key_template: string;
            /** Irreversible */
            irreversible: boolean;
            /** Key */
            key: string;
            /** Max Affected Rows */
            max_affected_rows: number | null;
            /** My Actions */
            my_actions: ("discover" | "manage" | "write")[];
            /** Name */
            name: string;
            owner: components["schemas"]["Member"];
            /** Params Schema */
            params_schema: {
                [key: string]: unknown;
            };
            source: components["schemas"]["Named"];
            /** Target */
            target: {
                [key: string]: unknown;
            };
            /** Timeout Seconds */
            timeout_seconds: number;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
            /** Version */
            version: number;
            /** Warnings */
            warnings: string[];
        };
        /** ActionRef */
        ActionRef: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Key */
            key: string;
            /** Name */
            name: string;
            /** Version */
            version: number;
        };
        /** ActionsOut */
        ActionsOut: {
            /** Items */
            items: components["schemas"]["ActionOut"][];
            /** Total */
            total: number;
        };
        /** ActorView */
        ActorView: {
            /** Id */
            id: string;
            /** Kind */
            kind: string;
            /** Name */
            name: string;
        };
        /** AiMeta */
        AiMeta: {
            degraded?: components["schemas"]["Degraded"] | null;
            /** Model */
            model: string;
            /** Provider */
            provider: string;
        };
        /** AiSettingsPatch */
        AiSettingsPatch: {
            /** Features */
            features?: {
                [key: string]: boolean;
            } | null;
            /** Monthly Token Limit */
            monthly_token_limit?: number | null;
            /** Samples To Model */
            samples_to_model?: boolean | null;
            /** User Daily Token Limit */
            user_daily_token_limit?: number | null;
        };
        /** AiSettingsView */
        AiSettingsView: {
            /** Enabled */
            enabled: boolean;
            /** Features */
            features: {
                [key: string]: boolean;
            };
            /** Model */
            model: string | null;
            /** Monthly Token Limit */
            monthly_token_limit: number;
            /** Provider */
            provider: string;
            /** Samples To Model */
            samples_to_model: boolean;
            /** User Daily Token Limit */
            user_daily_token_limit: number;
        };
        /** AiUsageView */
        AiUsageView: {
            /** By Day */
            by_day: components["schemas"]["DayUsage"][];
            /** By Feature */
            by_feature: components["schemas"]["FeatureUsage"][];
            /** By User */
            by_user: components["schemas"]["UserUsage"][];
            /** By User Total */
            by_user_total: number;
            /** By User Truncated */
            by_user_truncated: boolean;
            month: components["schemas"]["MonthUsage"];
            /** Timezone */
            timezone: string;
        };
        /** AppliedDataset */
        AppliedDataset: {
            /** Masked Columns */
            masked_columns: string[];
            /** Name */
            name: string;
            /** Row Filtered */
            row_filtered: boolean;
        };
        /** AppliedFilters */
        AppliedFilters: {
            /** Datasets */
            datasets: components["schemas"]["AppliedDataset"][];
            /** Filtered */
            filtered: boolean;
            /** Summary */
            summary: string;
        };
        /** AttributeInput */
        AttributeInput: {
            /** Dept Map */
            dept_map?: {
                [key: string]: unknown[];
            } | null;
            /**
             * Description
             * @default
             */
            description: string;
            /**
             * Inherit Down
             * @default true
             */
            inherit_down: boolean;
            /** Key */
            key: string;
            /** Label */
            label: string;
            /**
             * Multi
             * @default false
             */
            multi: boolean;
            /** Source */
            source: string;
            /** Value Type */
            value_type: string;
        };
        /** AttributePatch */
        AttributePatch: {
            /** Dept Map */
            dept_map?: {
                [key: string]: unknown[];
            } | null;
            /** Description */
            description?: string | null;
            /** Inherit Down */
            inherit_down?: boolean | null;
            /** Label */
            label?: string | null;
            /** Multi */
            multi?: boolean | null;
            /** Source */
            source?: string | null;
            /** Value Type */
            value_type?: string | null;
        };
        /** BatchBody */
        BatchBody: {
            /** Decisions */
            decisions: components["schemas"]["DecisionBody"][];
        };
        /** BatchOut */
        BatchOut: {
            /** Applied */
            applied: string[];
            /** Failed */
            failed: components["schemas"]["Failed"][];
        };
        /** Body */
        Body: {
            /**
             * Agent Enabled
             * @default false
             */
            agent_enabled: boolean;
            /** Confirm Template */
            confirm_template: string;
            /** Description */
            description: string;
            /**
             * Idempotency Key Template
             * @default
             */
            idempotency_key_template: string;
            /**
             * Irreversible
             * @default true
             */
            irreversible: boolean;
            /** Key */
            key: string;
            /** Max Affected Rows */
            max_affected_rows?: number | null;
            /** Name */
            name: string;
            /** Owner Id */
            owner_id?: string | null;
            /** Params Schema */
            params_schema: {
                [key: string]: unknown;
            };
            /**
             * Source Id
             * Format: uuid
             */
            source_id: string;
            /** Target */
            target: {
                [key: string]: unknown;
            };
            /**
             * Timeout Seconds
             * @default 10
             */
            timeout_seconds: number;
        };
        /** CatalogColumn */
        CatalogColumn: {
            /** Deprecated */
            deprecated: boolean;
            /** Description */
            description: string;
            /** Engine Type */
            engine_type: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Is System */
            is_system: boolean;
            /** Label */
            label: string;
            /** Logical Type */
            logical_type: string;
            /** Mask Fn */
            mask_fn: string | null;
            /**
             * My Rule
             * @enum {string}
             */
            my_rule: "visible" | "mask";
            /** Name */
            name: string;
            /** Nullable */
            nullable: boolean;
            /** Removed */
            removed: boolean;
            /** Semantic Type */
            semantic_type: string | null;
            /**
             * Sensitivity
             * @enum {string}
             */
            sensitivity: "public" | "internal" | "masked" | "secret";
            /** Sensitivity Auto Raised */
            sensitivity_auto_raised: boolean;
            /** Sensitivity Pending */
            sensitivity_pending: boolean;
            /** Suspected Credential */
            suspected_credential: boolean;
        };
        /** CatalogFreshness */
        CatalogFreshness: {
            /** Last Loaded At */
            last_loaded_at: string | null;
            /** Last Snapshot Id */
            last_snapshot_id: number | null;
            /** Stale */
            stale: boolean;
        };
        /** CatalogMember */
        CatalogMember: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Name */
            name: string;
        };
        /** CatalogSource */
        CatalogSource: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Key */
            key: string;
            /** Lifecycle */
            lifecycle: string;
            /** Name */
            name: string;
        };
        /** ColumnChange */
        ColumnChange: {
            /**
             * Confirm Sensitivity
             * @default false
             */
            confirm_sensitivity: boolean;
            /** Description */
            description?: string | null;
            /** Label */
            label?: string | null;
            /** Mask Fn */
            mask_fn?: ("mask_phone" | "mask_email" | "mask_id" | "mask_bank" | "mask_name" | "mask_address" | "mask_money_band" | "mask_year" | "mask_text" | "mask_null") | null;
            /** Name */
            name: string;
            /** Semantic Type */
            semantic_type?: ("money" | "quantity" | "percent" | "duration" | "time" | "level" | "category" | "person" | "org" | "place" | "code" | "name" | "phone" | "email" | "id_card" | "bank" | "text" | "file") | null;
            /** Sensitivity */
            sensitivity?: ("public" | "internal" | "masked" | "secret") | null;
        };
        /** ColumnOut */
        ColumnOut: {
            /** Deprecated */
            deprecated: boolean;
            /** Description */
            description: string;
            /** Engine Type */
            engine_type: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Is System */
            is_system: boolean;
            /** Label */
            label: string;
            /** Logical Type */
            logical_type: string;
            /** Mask Fn */
            mask_fn: ("mask_phone" | "mask_email" | "mask_id" | "mask_bank" | "mask_name" | "mask_address" | "mask_money_band" | "mask_year" | "mask_text" | "mask_null") | null;
            /**
             * My Rule
             * @enum {string}
             */
            my_rule: "visible" | "mask";
            /** Name */
            name: string;
            /** Nullable */
            nullable: boolean;
            /** Removed */
            removed: boolean;
            /** Semantic Type */
            semantic_type: ("money" | "quantity" | "percent" | "duration" | "time" | "level" | "category" | "person" | "org" | "place" | "code" | "name" | "phone" | "email" | "id_card" | "bank" | "text" | "file") | null;
            /**
             * Sensitivity
             * @enum {string}
             */
            sensitivity: "public" | "internal" | "masked" | "secret";
            /** Sensitivity Auto Raised */
            sensitivity_auto_raised: boolean;
            /** Sensitivity Pending */
            sensitivity_pending: boolean;
            /** Suspected Credential */
            suspected_credential: boolean;
        };
        /** ColumnsBody */
        ColumnsBody: {
            /** Columns */
            columns: components["schemas"]["ColumnChange"][];
            /** Source Config Version */
            source_config_version: number;
        };
        /** ColumnsOut */
        ColumnsOut: {
            /** Columns */
            columns: components["schemas"]["ColumnOut"][];
            /** Source Config Version */
            source_config_version: number;
        };
        /** ConnectionView */
        ConnectionView: {
            /** Egress Exception Exists */
            egress_exception_exists: boolean;
            /** Https */
            https: boolean;
            installation: components["schemas"]["Installation"];
            org_snapshot: components["schemas"]["OrgSnapshot"];
            pairing: components["schemas"]["Pairing"];
            /** Recent Failures */
            recent_failures: components["schemas"]["RecentFailure"][];
            /** Timezone */
            timezone: string | null;
        };
        /** Connectivity */
        Connectivity: {
            /** Category */
            category: string;
            /** Checked At */
            checked_at: string | null;
            /** Config Version Tested */
            config_version_tested: number | null;
            /** Needs Retest */
            needs_retest: boolean;
            /**
             * Status
             * @enum {string}
             */
            status: "unknown" | "ok" | "failed";
        };
        /** CredentialOut */
        CredentialOut: {
            /** Set */
            set: boolean;
            /** Updated At */
            updated_at?: string | null;
            /** Updated By */
            updated_by?: string | null;
        };
        /** DatasetDeleteBody */
        DatasetDeleteBody: {
            /** Confirm */
            confirm: boolean;
            /**
             * If Updated At
             * Format: date-time
             */
            if_updated_at: string;
            /** Policy Version */
            policy_version: number;
        };
        /** DatasetDetail */
        DatasetDetail: {
            /** Api Only */
            api_only: boolean;
            /** Columns */
            columns: components["schemas"]["CatalogColumn"][];
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Description */
            description: string;
            freshness: components["schemas"]["CatalogFreshness"];
            /** Full Name */
            full_name: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Kind
             * @enum {string}
             */
            kind: "federated" | "lake" | "api";
            /** Label */
            label: string;
            /** Large Table */
            large_table: boolean;
            /** My Actions */
            my_actions: string[];
            /** Name */
            name: string;
            /** Origin */
            origin: string;
            owner: components["schemas"]["CatalogMember"];
            /** Policy Version */
            policy_version?: number | null;
            /** Primary Key */
            primary_key: string[];
            /**
             * Quality Status
             * @enum {string}
             */
            quality_status: "ok" | "warn" | "failed" | "unknown";
            /** Required Filters */
            required_filters: string[];
            /** Row Estimate */
            row_estimate: number | null;
            /** Row Meaning */
            row_meaning: string;
            /** Schema Drift */
            schema_drift: {
                [key: string]: unknown;
            } | null;
            source: components["schemas"]["CatalogSource"] | null;
            /** Source Config Version */
            source_config_version?: number | null;
            /** Space */
            space: string;
            /** Storage */
            storage: ("ducklake" | "file_snapshot") | null;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
            /** Upstream Deleted */
            upstream_deleted: boolean;
        };
        /** DatasetList */
        DatasetList: {
            /** Items */
            items: components["schemas"]["DatasetRead"][];
            /** Total */
            total: number;
        };
        /** DatasetOut */
        DatasetOut: {
            /** Api Only */
            api_only: boolean;
            /** Columns */
            columns: components["schemas"]["ColumnOut"][];
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Description */
            description: string;
            freshness: components["schemas"]["Freshness"];
            /** Full Name */
            full_name: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Kind
             * @constant
             */
            kind: "api";
            /** Label */
            label: string;
            /** Large Table */
            large_table: boolean;
            /** My Actions */
            my_actions: string[];
            /** Name */
            name: string;
            /**
             * Origin
             * @constant
             */
            origin: "endpoint";
            owner: components["schemas"]["MemberOut"];
            /** Primary Key */
            primary_key: string[];
            /**
             * Quality Status
             * @enum {string}
             */
            quality_status: "ok" | "warn" | "failed" | "unknown";
            /** Required Filters */
            required_filters: string[];
            /** Row Estimate */
            row_estimate: number | null;
            /** Row Meaning */
            row_meaning: string;
            /** Schema Drift */
            schema_drift: {
                [key: string]: unknown;
            } | null;
            source: components["schemas"]["datafoundation__connect__http__dataset_routes__SourceOut"] | null;
            /** Source Config Version */
            source_config_version: number;
            /** Space */
            space: string;
            /** Storage */
            storage?: null;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
            /** Upstream Deleted */
            upstream_deleted: boolean;
        };
        /** DatasetPatch */
        DatasetPatch: {
            /** Description */
            description?: string | null;
            /**
             * If Updated At
             * Format: date-time
             */
            if_updated_at: string;
            /** Label */
            label?: string | null;
            /** Name */
            name?: string | null;
            /** Owner Id */
            owner_id?: string | null;
            /** Policy Version */
            policy_version: number;
            /** Primary Key */
            primary_key?: string[] | null;
            /** Required Filters */
            required_filters?: string[] | null;
            /** Row Meaning */
            row_meaning?: string | null;
            /** Source Config Version */
            source_config_version?: number | null;
        };
        /** DatasetRead */
        DatasetRead: {
            /** Api Only */
            api_only: boolean;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Description */
            description: string;
            freshness: components["schemas"]["CatalogFreshness"];
            /** Full Name */
            full_name: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Kind
             * @enum {string}
             */
            kind: "federated" | "lake" | "api";
            /** Label */
            label: string;
            /** Large Table */
            large_table: boolean;
            /** My Actions */
            my_actions: string[];
            /** Name */
            name: string;
            /** Origin */
            origin: string;
            owner: components["schemas"]["CatalogMember"];
            /** Primary Key */
            primary_key: string[];
            /**
             * Quality Status
             * @enum {string}
             */
            quality_status: "ok" | "warn" | "failed" | "unknown";
            /** Required Filters */
            required_filters: string[];
            /** Row Estimate */
            row_estimate: number | null;
            /** Row Meaning */
            row_meaning: string;
            /** Schema Drift */
            schema_drift: {
                [key: string]: unknown;
            } | null;
            source: components["schemas"]["CatalogSource"] | null;
            /** Space */
            space: string;
            /** Storage */
            storage: ("ducklake" | "file_snapshot") | null;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
            /** Upstream Deleted */
            upstream_deleted: boolean;
        };
        /** DatasetRef */
        DatasetRef: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Name */
            name: string;
        };
        /** DatasetRegistration */
        DatasetRegistration: {
            /**
             * Description
             * @default
             */
            description: string;
            /** Endpoint */
            endpoint?: string | null;
            /** Hidden Columns */
            hidden_columns?: string[];
            /**
             * Label
             * @default
             */
            label: string;
            /**
             * Method
             * @enum {string}
             */
            method: "table" | "view_sql" | "endpoint";
            /** Name */
            name?: string | null;
            /** Object Id */
            object_id?: string | null;
            /** Primary Key */
            primary_key?: string[] | null;
            /** Required Filters */
            required_filters?: string[];
            /** Source Config Version */
            source_config_version: number;
            /**
             * Source Id
             * Format: uuid
             */
            source_id: string;
            /** View Sql */
            view_sql?: string | null;
        };
        /** DayUsage */
        DayUsage: {
            /** Calls */
            calls: number;
            /**
             * Day
             * Format: date
             */
            day: string;
            /** Input Tokens */
            input_tokens: number;
            /** Output Tokens */
            output_tokens: number;
            /** Used */
            used: number;
        };
        /** DecisionBody */
        DecisionBody: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Op
             * @enum {string}
             */
            op: "accept" | "reject";
            /** Value */
            value?: unknown;
        };
        /** Degraded */
        Degraded: {
            /** Reason */
            reason: string;
        };
        /** DeleteConfirm */
        DeleteConfirm: {
            /**
             * Cascade Datasets
             * @constant
             */
            cascade_datasets: true;
            /**
             * Delete Data
             * @default false
             */
            delete_data: boolean;
            /** Impact Digest */
            impact_digest: string;
        };
        /** DeletePolicyBody */
        DeletePolicyBody: {
            mark?: components["schemas"]["MarkBody"] | null;
            /**
             * Mode
             * @default none
             * @enum {string}
             */
            mode: "none" | "mark";
            unmark_value?: components["schemas"]["JsonValue"];
        };
        /** DirectRefreshBody */
        DirectRefreshBody: {
            /** Confirm New Columns */
            confirm_new_columns?: string[];
            /**
             * If Updated At
             * Format: date-time
             */
            if_updated_at: string;
            /** Policy Version */
            policy_version: number;
            /** Source Config Version */
            source_config_version: number;
        };
        /** DirectRefreshOut */
        DirectRefreshOut: {
            /** Api Only */
            api_only: boolean;
            /** Columns */
            columns: components["schemas"]["CatalogColumn"][];
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Description */
            description: string;
            freshness: components["schemas"]["CatalogFreshness"];
            /** Full Name */
            full_name: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Kind
             * @enum {string}
             */
            kind: "federated" | "lake" | "api";
            /** Label */
            label: string;
            /** Large Table */
            large_table: boolean;
            /** My Actions */
            my_actions: string[];
            /** Name */
            name: string;
            /** Origin */
            origin: string;
            owner: components["schemas"]["CatalogMember"];
            /** Policy Version */
            policy_version?: number | null;
            /** Primary Key */
            primary_key: string[];
            /**
             * Quality Status
             * @enum {string}
             */
            quality_status: "ok" | "warn" | "failed" | "unknown";
            /** Refresh Pending */
            refresh_pending: boolean;
            /** Required Filters */
            required_filters: string[];
            /** Reviewable New Columns */
            reviewable_new_columns?: string[];
            /** Row Estimate */
            row_estimate: number | null;
            /** Row Meaning */
            row_meaning: string;
            /** Schema Drift */
            schema_drift: {
                [key: string]: unknown;
            } | null;
            source: components["schemas"]["CatalogSource"] | null;
            /** Source Config Version */
            source_config_version?: number | null;
            /** Space */
            space: string;
            /** Storage */
            storage: ("ducklake" | "file_snapshot") | null;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
            /** Upstream Deleted */
            upstream_deleted: boolean;
        };
        /** Discovery */
        Discovery: {
            /** Discovered At */
            discovered_at: string | null;
            /** Last Seq */
            last_seq: number | null;
            /**
             * Status
             * @enum {string}
             */
            status: "never" | "running" | "succeeded" | "failed" | "stale";
            /** Truncated */
            truncated: boolean;
        };
        /** DiscoveryAccepted */
        DiscoveryAccepted: {
            /**
             * Discovery Id
             * Format: uuid
             */
            discovery_id: string;
            /**
             * Job Id
             * Format: uuid
             */
            job_id: string;
        };
        /** DiscoveryInfo */
        DiscoveryInfo: {
            /** Diff */
            diff: {
                [key: string]: unknown;
            };
            /**
             * Finished At
             * Format: date-time
             */
            finished_at: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Seq */
            seq: number;
            /** Truncated */
            truncated: boolean;
        };
        /** DraftBody */
        DraftBody: {
            /** Auth Name */
            auth_name?: string | null;
            /**
             * Auth Type
             * @default auto
             * @enum {string}
             */
            auth_type: "auto" | "none" | "bearer" | "basic" | "api_key_header" | "api_key_query" | "oauth2_client_credentials";
            /** Base Url */
            base_url: string;
            /**
             * Client Id
             * @default
             */
            client_id: string;
            /**
             * Doc Format
             * @default auto
             * @enum {string}
             */
            doc_format: "auto" | "openapi" | "text";
            /** Document */
            document: string;
            /**
             * Hint
             * @default
             */
            hint: string;
            /** Token Url */
            token_url?: string | null;
            /**
             * Username
             * @default
             */
            username: string;
        };
        /** DraftOut */
        DraftOut: {
            ai: components["schemas"]["AiMeta"];
            /** Checks */
            checks: {
                [key: string]: unknown;
            };
            /** Content */
            content: {
                [key: string]: unknown;
            } | null;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /**
             * Expires At
             * Format: date-time
             */
            expires_at: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Kind */
            kind: string;
            /** Status */
            status: string;
        };
        /** DraftTest */
        DraftTest: {
            /**
             * Allow Actions
             * @default false
             */
            allow_actions: boolean;
            /** Config */
            config: {
                [key: string]: unknown;
            };
            /** Credentials */
            credentials?: {
                [key: string]: string;
            };
            /**
             * Description
             * @default
             */
            description: string;
            /** Key */
            key: string;
            /** Max Concurrency */
            max_concurrency?: number | null;
            /** Name */
            name: string;
            /** Network */
            network?: {
                [key: string]: unknown;
            } | null;
            /** Owner Id */
            owner_id?: string | null;
            /** Params */
            params?: {
                [key: string]: unknown;
            };
            /**
             * Query Timeout Seconds
             * @default 30
             */
            query_timeout_seconds: number;
            /** Type */
            type: string;
        };
        /** EditableOverrides */
        EditableOverrides: {
            export?: components["schemas"]["Override"] | null;
            sql?: components["schemas"]["Override"] | null;
            web?: components["schemas"]["Override"] | null;
        };
        /** ExecuteBody */
        ExecuteBody: {
            /**
             * Confirm Irreversible
             * @default false
             */
            confirm_irreversible: boolean;
        };
        /** ExplainInput */
        ExplainInput: {
            /**
             * Action
             * @default query
             */
            action: string;
            /** At */
            at?: string | null;
            /**
             * Channel
             * @default web
             */
            channel: string;
            resource: components["schemas"]["ResourceInput"];
            subject: components["schemas"]["SubjectInput"];
        };
        /** ExportError */
        ExportError: {
            /** Code */
            code: string;
            /** Message */
            message: string;
        };
        /** ExportList */
        ExportList: {
            /** Items */
            items: components["schemas"]["ExportResponse"][];
            /** Total */
            total: number;
        };
        /**
         * ExportRequest
         * @description Only query CSV/XLSX are advertised; other kinds fail validation.
         */
        ExportRequest: {
            /**
             * Format
             * @enum {string}
             */
            format: "csv" | "xlsx";
            /**
             * Kind
             * @constant
             */
            kind: "query";
            /** Sql */
            sql: string;
        };
        /** ExportResponse */
        ExportResponse: {
            /** Byte Size */
            byte_size: number | null;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Downloaded At */
            downloaded_at: string | null;
            error: components["schemas"]["ExportError"] | null;
            /** File Available */
            file_available: boolean;
            /** Finished At */
            finished_at: string | null;
            /** Format */
            format: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Kind */
            kind: string;
            /** Row Count */
            row_count: number | null;
            /** Status */
            status: string;
            /** Truncated */
            truncated: boolean;
        };
        /** Failed */
        Failed: {
            /** Code */
            code: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
        };
        /** FeatureInput */
        FeatureInput: {
            /** Features */
            features: string[];
        };
        /** FeatureUsage */
        FeatureUsage: {
            /** Calls */
            calls: number;
            /** Feature */
            feature: string;
            /** Input Tokens */
            input_tokens: number;
            /** Output Tokens */
            output_tokens: number;
            /** Used */
            used: number;
        };
        /** FieldBody */
        FieldBody: {
            /** Column */
            column?: string | string[] | {
                [key: string]: string;
            } | null;
            constant?: components["schemas"]["JsonValue"];
            /** Property */
            property: string;
            transform?: components["schemas"]["TransformBody"] | null;
        };
        /** FileVersionResponse */
        FileVersionResponse: {
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Encoding */
            encoding: string;
            /** Encoding Confidence */
            encoding_confidence: number | null;
            /** Error Code */
            error_code: string;
            /** Error Details */
            error_details: {
                [key: string]: unknown;
            } | null;
            /** File Name */
            file_name: string;
            /** Format */
            format: string | null;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Job Id */
            job_id: string | null;
            /** Options */
            options: {
                [key: string]: unknown;
            };
            /** Original Deleted At */
            original_deleted_at: string | null;
            /** Parsed At */
            parsed_at: string | null;
            /** Sha256 */
            sha256: string;
            /** Sheets */
            sheets: {
                [key: string]: unknown;
            }[];
            /** Size Bytes */
            size_bytes: number;
            /**
             * Source Id
             * Format: uuid
             */
            source_id: string;
            /** Status */
            status: string;
        };
        /** Freshness */
        Freshness: {
            /** Last Loaded At */
            last_loaded_at: string | null;
            /** Last Snapshot Id */
            last_snapshot_id: number | null;
            /** Stale */
            stale: boolean;
        };
        /** GrantInput */
        GrantInput: {
            /** Actions */
            actions: string[];
            /** Channels */
            channels?: string[] | null;
            /**
             * Column Default
             * @default by_sensitivity
             */
            column_default: string;
            /** Column Rules */
            column_rules?: {
                [key: string]: string;
            } | null;
            /**
             * Note
             * @default
             */
            note: string;
            resource: components["schemas"]["Ref"];
            /** Row Filter */
            row_filter?: {
                [key: string]: unknown;
            } | null;
            subject: components["schemas"]["Ref"];
            /** Valid From */
            valid_from?: string | null;
            /** Valid Until */
            valid_until?: string | null;
            /** Version */
            version?: number | null;
        };
        /** GraphEdge */
        GraphEdge: {
            /** From */
            from: string;
            /** To */
            to: string;
            via: components["schemas"]["GraphVia"];
        };
        /** GraphNode */
        GraphNode: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Label */
            label: string;
            /** Name */
            name: string;
            /**
             * Type
             * @enum {string}
             */
            type: "source" | "dataset";
        };
        /** GraphOut */
        GraphOut: {
            /** Edges */
            edges: components["schemas"]["GraphEdge"][];
            /** Hidden Count */
            hidden_count: number;
            /** Nodes */
            nodes: components["schemas"]["GraphNode"][];
            /** Truncated */
            truncated: boolean;
        };
        /** GraphVia */
        GraphVia: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Type
             * @enum {string}
             */
            type: "registration" | "upload";
        };
        /** HTTPValidationError */
        HTTPValidationError: {
            /** Detail */
            detail?: components["schemas"]["ValidationError"][];
        };
        /** HistoryItem */
        HistoryItem: {
            /** Duration Ms */
            duration_ms: number;
            /** Error Code */
            error_code: string;
            /**
             * Occurred At
             * Format: date-time
             */
            occurred_at: string;
            /** Query Id */
            query_id: string | null;
            /** Rows Returned */
            rows_returned: number;
            /** Sql Preview */
            sql_preview: string;
            /** Status */
            status: string;
        };
        /** HistoryResponse */
        HistoryResponse: {
            /** Items */
            items: components["schemas"]["HistoryItem"][];
            /** Total */
            total: number;
        };
        /** IdentityBody */
        IdentityBody: {
            /**
             * Mode
             * @enum {string}
             */
            mode: "identity" | "unique_property";
            /** Parts */
            parts: components["schemas"]["IdentityPartBody"][];
        };
        /** IdentityPartBody */
        IdentityPartBody: {
            /** Column */
            column: string;
            /** Property */
            property: string;
        };
        /** ImpactConfirm */
        ImpactConfirm: {
            /** Impact Digest */
            impact_digest: string;
        };
        /** ImpactItem */
        ImpactItem: {
            /**
             * Depth
             * @default 1
             */
            depth: number;
            /** Effect */
            effect: string;
            /** Id */
            id: string | null;
            /** Kind */
            kind: string;
            /** Name */
            name: string | null;
        };
        /** ImpactOut */
        ImpactOut: {
            /** Blocked */
            blocked: boolean;
            /** Impact Digest */
            impact_digest: string;
            /** Items */
            items: components["schemas"]["ImpactItem"][];
            /** Total */
            total: number;
            /**
             * Truncated
             * @default false
             */
            truncated: boolean;
        };
        /** Installation */
        Installation: {
            /** Missing Scopes */
            missing_scopes: string[];
            /** Scopes */
            scopes: string[];
            /** Status */
            status: string | null;
        };
        /** IntegrityCheck */
        IntegrityCheck: {
            /** Anchors Checked */
            anchors_checked: number;
            /** Checked At */
            checked_at: string | null;
            /** First Bad Anchor Id */
            first_bad_anchor_id?: string | null;
            /**
             * Status
             * @enum {string}
             */
            status: "ok" | "mismatch" | "error" | "unverified";
        };
        /** IntegrityView */
        IntegrityView: {
            /** Last Anchor At */
            last_anchor_at: string | null;
            latest_check: components["schemas"]["IntegrityCheck"] | null;
        };
        /** JobOut */
        JobOut: {
            /**
             * Job Id
             * Format: uuid
             */
            job_id: string;
        };
        /** JobResponse */
        JobResponse: {
            /**
             * Job Id
             * Format: uuid
             */
            job_id: string;
        };
        /** JobView */
        JobView: {
            /** Attempts */
            attempts: number;
            /** Cancelable */
            cancelable: boolean;
            /** Export Id */
            export_id: string | null;
            /** Finished At */
            finished_at: string | null;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Kind */
            kind: string;
            /** Kind Label */
            kind_label: string;
            /** Last Error */
            last_error: string;
            /** Max Attempts */
            max_attempts: number;
            progress: components["schemas"]["Progress"] | null;
            /** Requested By */
            requested_by: string | null;
            /** Result */
            result?: null;
            /** Result Link */
            result_link: string | null;
            /**
             * Run At
             * Format: date-time
             */
            run_at: string;
            /** Started At */
            started_at: string | null;
            /**
             * Status
             * @enum {string}
             */
            status: "pending" | "running" | "done" | "failed" | "canceled";
            target: components["schemas"]["Target"];
        };
        /** JobsPage */
        JobsPage: {
            /** Items */
            items: components["schemas"]["JobView"][];
            /** Total */
            total: number;
        };
        JsonValue: unknown;
        /** LandBody */
        LandBody: {
            /** Expected Preview Job Id */
            expected_preview_job_id?: string | null;
            /** Sheets */
            sheets: components["schemas"]["SheetChoice"][];
            /**
             * Write Mode
             * @default replace
             * @enum {string}
             */
            write_mode: "replace" | "append";
        };
        /** LifecycleCounts */
        LifecycleCounts: {
            /** Disabled */
            disabled: number;
            /** Draft */
            draft: number;
            /** Enabled */
            enabled: number;
        };
        /** Limit */
        Limit: {
            /** Max Bytes */
            max_bytes: number;
            /** Max Rows */
            max_rows: number;
            /** Timeout Seconds */
            timeout_seconds: number;
        };
        /** LimitInput */
        LimitInput: {
            tenant: components["schemas"]["EditableOverrides"];
        };
        /** LimitsInput */
        LimitsInput: {
            /** Max Rows */
            max_rows?: number | null;
            /** Timeout Seconds */
            timeout_seconds?: number | null;
        };
        /** LimitsView */
        LimitsView: {
            /** Access Log Retention Days */
            access_log_retention_days: number;
            /** Editable Channels */
            editable_channels: ("web" | "sql" | "export")[];
            /** Minimum */
            minimum: {
                [key: string]: components["schemas"]["Limit"];
            };
            /** Platform */
            platform: {
                [key: string]: components["schemas"]["Limit"];
            };
            /** Read Only Reasons */
            read_only_reasons: {
                [key: string]: string;
            };
            /** Tenant */
            tenant: {
                [key: string]: components["schemas"]["Override"] | null;
            };
            /** Unsupported Existing */
            unsupported_existing: boolean;
        };
        /** LinkResponse */
        LinkResponse: {
            /**
             * Expires At
             * Format: date-time
             */
            expires_at: string;
            /** Url */
            url: string;
        };
        /** MarkBody */
        MarkBody: {
            /** Property */
            property: string;
            value: components["schemas"]["JsonValue"];
        };
        /** MasterSyncCapabilities */
        MasterSyncCapabilities: {
            /** Cron */
            cron: boolean;
            /** Manual */
            manual: boolean;
            /** Min Interval Seconds */
            min_interval_seconds: number | null;
        };
        /** MasterSyncInput */
        MasterSyncInput: {
            /**
             * Batch Size
             * @default 500
             */
            batch_size: number;
            delete_policy?: components["schemas"]["DeletePolicyBody"];
            /**
             * Enabled
             * @default false
             */
            enabled: boolean;
            /** Fields */
            fields: components["schemas"]["FieldBody"][];
            /**
             * Filter
             * @default
             */
            filter: string;
            identity: components["schemas"]["IdentityBody"];
            /** Key */
            key?: string | null;
            /** Name */
            name: string;
            /** Object Type */
            object_type: string;
            /** Owner Id */
            owner_id?: string | null;
            schedule: components["schemas"]["ScheduleBody"];
            /**
             * Source Dataset Id
             * Format: uuid
             */
            source_dataset_id: string;
        };
        /** MasterSyncList */
        MasterSyncList: {
            /** Items */
            items: components["schemas"]["MasterSyncOut"][];
            /** Total */
            total: number;
        };
        /** MasterSyncOut */
        MasterSyncOut: {
            /**
             * Batch Size
             * @default 500
             */
            batch_size: number;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Created By */
            created_by: string | null;
            delete_policy?: components["schemas"]["DeletePolicyBody"];
            /**
             * Enabled
             * @default false
             */
            enabled: boolean;
            /** Fields */
            fields: components["schemas"]["FieldBody"][];
            /**
             * Filter
             * @default
             */
            filter: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            identity: components["schemas"]["IdentityBody"];
            /** Invalid Reason */
            invalid_reason: {
                [key: string]: string;
            } | null;
            /** Key */
            key: string;
            last_run?: components["schemas"]["datafoundation__connect__master_sync__routes__RunOut"] | null;
            /** Name */
            name: string;
            /** Object Type */
            object_type: string;
            /**
             * Owner Id
             * Format: uuid
             */
            owner_id: string;
            schedule: components["schemas"]["ScheduleBody"];
            /**
             * Source Dataset Id
             * Format: uuid
             */
            source_dataset_id: string;
            /**
             * State
             * @enum {string}
             */
            state: "ok" | "invalid" | "paused_upstream";
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
        };
        /** MasterSyncUpdate */
        MasterSyncUpdate: {
            /**
             * Batch Size
             * @default 500
             */
            batch_size: number;
            delete_policy?: components["schemas"]["DeletePolicyBody"];
            /**
             * Enabled
             * @default false
             */
            enabled: boolean;
            /** Fields */
            fields: components["schemas"]["FieldBody"][];
            /**
             * Filter
             * @default
             */
            filter: string;
            identity: components["schemas"]["IdentityBody"];
            /** If Updated At */
            if_updated_at?: string | null;
            /** Key */
            key?: string | null;
            /** Name */
            name: string;
            /** Object Type */
            object_type: string;
            /** Owner Id */
            owner_id?: string | null;
            schedule: components["schemas"]["ScheduleBody"];
            /**
             * Source Dataset Id
             * Format: uuid
             */
            source_dataset_id: string;
        };
        /** Me */
        Me: {
            ai: components["schemas"]["MeAi"];
            deployment: components["schemas"]["MeDeployment"];
            /** Features */
            features: string[];
            limits: components["schemas"]["MeLimits"];
            /** Notices */
            notices: components["schemas"]["MeNotice"][];
            session: components["schemas"]["MeSession"];
            tenant: components["schemas"]["MeTenant"];
            /** Timezone */
            timezone: string;
            user: components["schemas"]["MeUser"];
            versions: components["schemas"]["MeVersions"];
            /**
             * Week Start
             * @enum {string}
             */
            week_start: "monday" | "sunday";
            zens: components["schemas"]["MeZens"];
        };
        /** MeAi */
        MeAi: {
            degraded?: components["schemas"]["MeAiDegraded"] | null;
            /** Enabled */
            enabled: boolean;
            /** Model */
            model?: string | null;
            /** Provider */
            provider: string;
        };
        /** MeAiDegraded */
        MeAiDegraded: {
            /** Reason */
            reason: string;
        };
        /** MeDepartment */
        MeDepartment: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Name */
            name: string;
        };
        /** MeDeployment */
        MeDeployment: {
            /** Lake Enabled */
            lake_enabled: boolean;
            /**
             * Mode
             * @enum {string}
             */
            mode: "single" | "saas";
            /** Phase Features */
            phase_features: string[];
            /** Proxy Enabled */
            proxy_enabled: boolean;
            /** Push Enabled */
            push_enabled: boolean;
            /** Tier */
            tier: number;
            /** Worker */
            worker: boolean;
        };
        /** MeLimit */
        MeLimit: {
            /** Max Rows */
            max_rows: number;
            /** Timeout Seconds */
            timeout_seconds: number;
        };
        /** MeLimits */
        MeLimits: {
            export: components["schemas"]["MeLimit"];
            sql: components["schemas"]["MeLimit"];
            web: components["schemas"]["MeLimit"];
        };
        /** MeNotice */
        MeNotice: {
            /** Code */
            code: string;
            /**
             * Level
             * @enum {string}
             */
            level: "info" | "warning";
        };
        /** MeSession */
        MeSession: {
            /**
             * Expires At
             * Format: date-time
             */
            expires_at: string;
            /** Idle Timeout Seconds */
            idle_timeout_seconds: number;
        };
        /** MeTenant */
        MeTenant: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Name */
            name: string;
        };
        /** MeUser */
        MeUser: {
            department?: components["schemas"]["MeDepartment"] | null;
            /** Email */
            email: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Identity
             * @enum {string}
             */
            identity: "owner" | "admin" | "member";
            /** Name */
            name: string;
        };
        /** MeVersions */
        MeVersions: {
            /** App */
            app: string;
        };
        /** MeZens */
        MeZens: {
            /** Web Url */
            web_url: string;
        };
        /** Member */
        Member: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Name */
            name: string;
        };
        /** MemberOut */
        MemberOut: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Name */
            name: string;
        };
        /** MonthUsage */
        MonthUsage: {
            /** Limit */
            limit: number;
            /** Reserved */
            reserved: number;
            /** Used */
            used: number;
        };
        /** Named */
        Named: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Key */
            key: string;
            /** Name */
            name: string;
        };
        /** Notification */
        Notification: {
            /** Body */
            body: string;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Kind */
            kind: string;
            /** Link */
            link: string;
            /** Read */
            read: boolean;
            ref: components["schemas"]["NotificationRef"];
            /** Title */
            title: string;
        };
        /** NotificationRef */
        NotificationRef: {
            /** Id */
            id: string;
            /** Type */
            type: string;
        };
        /** NotificationsPage */
        NotificationsPage: {
            /** Items */
            items: components["schemas"]["Notification"][];
            /** Total */
            total: number;
            /** Unread Count */
            unread_count: number;
        };
        /** ObjectColumn */
        ObjectColumn: {
            /** Comment */
            comment: string;
            /** Inferred */
            inferred: boolean;
            /** Logical Type */
            logical_type: string;
            /** Name */
            name: string;
            /** Native Type */
            native_type: string;
            /** Nullable */
            nullable: boolean;
            /** Ordinal */
            ordinal: number;
        };
        /** OperationExport */
        OperationExport: {
            filters: components["schemas"]["OperationFilters"];
            /**
             * Format
             * @enum {string}
             */
            format: "csv" | "xlsx";
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            kind: "operations";
        };
        /** OperationFilters */
        OperationFilters: {
            /** Action */
            action?: string | null;
            /** Actor Id */
            actor_id?: string | null;
            /**
             * From
             * Format: date-time
             */
            from: string;
            /** Outcome */
            outcome?: string | null;
            /** Target */
            target?: string | null;
            /**
             * To
             * Format: date-time
             */
            to: string;
        };
        /** OperationLogEntry */
        OperationLogEntry: {
            /** Action */
            action: string;
            actor: components["schemas"]["ActorView"];
            /** After */
            after: {
                [key: string]: string | number | boolean | null;
            } | null;
            /** Before */
            before: {
                [key: string]: string | number | boolean | null;
            } | null;
            /** Detail */
            detail: {
                [key: string]: string | number | boolean | null;
            } | null;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Occurred At
             * Format: date-time
             */
            occurred_at: string;
            /** Outcome */
            outcome: string;
            /** Request Id */
            request_id: string | null;
            target: components["schemas"]["TargetView"];
            /** Turn Id */
            turn_id: string | null;
        };
        /** OperationPage */
        OperationPage: {
            /** Items */
            items: components["schemas"]["OperationLogEntry"][];
            /** Total */
            total: number;
        };
        /** Options */
        Options: {
            /** Column Overrides */
            column_overrides?: {
                [key: string]: unknown;
            };
            /**
             * Delimiter
             * @default auto
             * @enum {string}
             */
            delimiter: "auto" | "," | ";" | "\t" | "|";
            /**
             * Encoding
             * @default auto
             */
            encoding: string;
            /** Format */
            format?: ("csv" | "xlsx") | null;
            /**
             * Header
             * @default auto
             */
            header: ("auto" | "true" | "false") | boolean;
            /** Sheets */
            sheets?: string[];
            /**
             * Skip Rows
             * @default 0
             */
            skip_rows: number;
            /**
             * Write Mode
             * @default replace
             * @enum {string}
             */
            write_mode: "replace" | "append";
        };
        /** OrgSnapshot */
        OrgSnapshot: {
            /** Authz Version */
            authz_version: number | null;
            /** Member Count */
            member_count: number | null;
            /** Stale Seconds */
            stale_seconds: number | null;
            /** Synced At */
            synced_at: string | null;
        };
        /** Override */
        Override: {
            /** Max Bytes */
            max_bytes?: number | null;
            /** Max Rows */
            max_rows?: number | null;
            /** Timeout Seconds */
            timeout_seconds?: number | null;
        };
        /** Pairing */
        Pairing: {
            /** Last Error Code */
            last_error_code: string | null;
            /** Paired At */
            paired_at: string | null;
            /** Protocol Version */
            protocol_version: string | null;
            /** State */
            state: string;
            /** Zens Host */
            zens_host: string | null;
        };
        /** PreviewBody */
        PreviewBody: {
            /**
             * Author Trial
             * @default false
             */
            author_trial: boolean;
            /** Params */
            params: {
                [key: string]: unknown;
            };
        };
        /** PreviewOut */
        PreviewOut: {
            /**
             * Action Run Id
             * Format: uuid
             */
            action_run_id: string;
            /** Affected Rows */
            affected_rows: number | null;
            /**
             * Expires At
             * Format: date-time
             */
            expires_at: string;
            /** Irreversible */
            irreversible: boolean;
            /** Preview Rows */
            preview_rows: {
                [key: string]: unknown;
            }[];
            /** Preview Truncated */
            preview_truncated: boolean;
            /** Previewable */
            previewable: boolean;
            /** Summary */
            summary: string;
            /** Warnings */
            warnings: string[];
        };
        /** Progress */
        Progress: {
            /** Done */
            done: number;
            /** Total */
            total: number;
            /** Unit */
            unit: string;
        };
        /** QueryColumn */
        QueryColumn: {
            /** Masked */
            masked: boolean;
            /** Name */
            name: string;
            /** Type */
            type: string;
        };
        /** QueryInput */
        QueryInput: {
            /**
             * Context
             * @enum {string}
             */
            context: "console" | "dataset_sample";
            limits?: components["schemas"]["LimitsInput"];
            /** Query Id */
            query_id?: string | null;
            /** Sql */
            sql: string;
        };
        /** QueryResponse */
        QueryResponse: {
            applied: components["schemas"]["AppliedFilters"];
            /** Columns */
            columns: components["schemas"]["QueryColumn"][];
            /** Elapsed Ms */
            elapsed_ms: number;
            /**
             * Query Id
             * Format: uuid
             */
            query_id: string;
            /** Row Count */
            row_count: number;
            /** Rows */
            rows: unknown[][];
            /** Truncated */
            truncated: boolean;
            /** Truncated By */
            truncated_by: ("rows" | "bytes") | null;
        };
        /** ReadInput */
        ReadInput: {
            /** All */
            all?: boolean | null;
            /** Ids */
            ids?: string[] | null;
        };
        /** RecentFailure */
        RecentFailure: {
            /**
             * At
             * Format: date-time
             */
            at: string;
            /**
             * Category
             * @enum {string}
             */
            category: "pairing" | "org_snapshot";
        };
        /** Ref */
        Ref: {
            /** Ref */
            ref?: string | null;
            /** Type */
            type: string;
        };
        /** RegisteredColumnsBody */
        RegisteredColumnsBody: {
            /** Columns */
            columns: components["schemas"]["ColumnChange"][];
            /**
             * If Updated At
             * Format: date-time
             */
            if_updated_at: string;
            /** Policy Version */
            policy_version: number;
            /** Source Config Version */
            source_config_version?: number | null;
        };
        /** RegisteredColumnsOut */
        RegisteredColumnsOut: {
            /** Columns */
            columns: components["schemas"]["ColumnOut"][];
            /** Policy Version */
            policy_version: number | null;
            /** Source Config Version */
            source_config_version: number | null;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
        };
        /** RegisteredDataset */
        RegisteredDataset: {
            /** Api Only */
            api_only: boolean;
            /** Catalog Job Id */
            catalog_job_id?: string | null;
            /** Columns */
            columns: components["schemas"]["CatalogColumn"][];
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Description */
            description: string;
            freshness: components["schemas"]["CatalogFreshness"];
            /** Full Name */
            full_name: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Kind
             * @enum {string}
             */
            kind: "federated" | "lake" | "api";
            /** Label */
            label: string;
            /** Large Table */
            large_table: boolean;
            /** My Actions */
            my_actions: string[];
            /** Name */
            name: string;
            /** Origin */
            origin: string;
            owner: components["schemas"]["CatalogMember"];
            /** Policy Version */
            policy_version?: number | null;
            /** Primary Key */
            primary_key: string[];
            /**
             * Quality Status
             * @enum {string}
             */
            quality_status: "ok" | "warn" | "failed" | "unknown";
            /** Required Filters */
            required_filters: string[];
            /** Row Estimate */
            row_estimate: number | null;
            /** Row Meaning */
            row_meaning: string;
            /** Schema Drift */
            schema_drift: {
                [key: string]: unknown;
            } | null;
            source: components["schemas"]["CatalogSource"] | null;
            /** Source Config Version */
            source_config_version?: number | null;
            /** Space */
            space: string;
            /** Storage */
            storage: ("ducklake" | "file_snapshot") | null;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
            /** Upstream Deleted */
            upstream_deleted: boolean;
        };
        /** ReparseBody */
        ReparseBody: {
            options: components["schemas"]["Options"];
        };
        /** ResourceInput */
        ResourceInput: {
            /** Id */
            id?: string | null;
            /** Name */
            name?: string | null;
            /** Type */
            type: string;
        };
        /** RunCreatedOut */
        RunCreatedOut: {
            /**
             * Job Id
             * Format: uuid
             */
            job_id: string;
            /**
             * Run Id
             * Format: uuid
             */
            run_id: string;
        };
        /** RunError */
        RunError: {
            /** Code */
            code: string;
            /** Message */
            message: string;
        };
        /** RunInput */
        RunInput: {
            /**
             * Full
             * @default false
             */
            full: boolean;
        };
        /** RunList */
        RunList: {
            /** Items */
            items: components["schemas"]["datafoundation__connect__master_sync__routes__RunOut"][];
            /** Total */
            total: number;
        };
        /** RunsOut */
        RunsOut: {
            /** Items */
            items: components["schemas"]["datafoundation__actions__routes__RunOut"][];
            /** Total */
            total: number;
        };
        /** SampleColumnOut */
        SampleColumnOut: {
            /** Logical Type */
            logical_type: string;
            /** Name */
            name: string;
        };
        /** SampleOut */
        SampleOut: {
            /** Columns */
            columns: components["schemas"]["SampleColumnOut"][];
            /** Rows */
            rows: (string | null)[][];
            /** Truncated */
            truncated: boolean;
        };
        /** SavedTest */
        SavedTest: {
            /** Params */
            params?: {
                [key: string]: unknown;
            };
        };
        /** ScheduleBody */
        ScheduleBody: {
            /** Cron */
            cron?: string | null;
            /** Timezone */
            timezone?: string | null;
            /**
             * Type
             * @enum {string}
             */
            type: "manual" | "cron";
        };
        /** SearchItem */
        SearchItem: {
            /** Description */
            description: string;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Kind
             * @enum {string}
             */
            kind: "dataset" | "action";
            /** Label */
            label: string;
            /** Name */
            name: string;
            /** Score */
            score: number;
        };
        /** SearchOut */
        SearchOut: {
            /** Items */
            items: components["schemas"]["SearchItem"][];
            /** Total */
            total: number;
        };
        /** SelfExplainInput */
        SelfExplainInput: {
            /**
             * Channel
             * @default web
             */
            channel: string;
            /** Dataset */
            dataset: string;
        };
        /** SheetChoice */
        SheetChoice: {
            /** Column Overrides */
            column_overrides?: {
                [key: string]: unknown;
            };
            /** Name */
            name: string;
            /** Table Name */
            table_name: string;
        };
        /** SourceIn */
        SourceIn: {
            /**
             * Allow Actions
             * @default false
             */
            allow_actions: boolean;
            /** Config */
            config: {
                [key: string]: unknown;
            };
            /** Credentials */
            credentials?: {
                [key: string]: string;
            };
            /**
             * Description
             * @default
             */
            description: string;
            /** Key */
            key: string;
            /** Max Concurrency */
            max_concurrency?: number | null;
            /** Name */
            name: string;
            /** Network */
            network?: {
                [key: string]: unknown;
            } | null;
            /** Owner Id */
            owner_id?: string | null;
            /**
             * Query Timeout Seconds
             * @default 30
             */
            query_timeout_seconds: number;
            /** Type */
            type: string;
        };
        /** SourceObject */
        SourceObject: {
            /** Bytes Estimate */
            bytes_estimate?: number | null;
            /** Columns */
            columns?: components["schemas"]["ObjectColumn"][] | null;
            /** Comment */
            comment: string;
            /** Hidden */
            hidden: boolean;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Object Kind */
            object_kind: string;
            /** Object Name */
            object_name: string;
            /** Primary Key */
            primary_key: string[];
            /** Registered Dataset Id */
            registered_dataset_id?: string | null;
            /** Row Estimate */
            row_estimate?: number | null;
            /** Schema Name */
            schema_name: string;
        };
        /** SourceObjects */
        SourceObjects: {
            discovery: components["schemas"]["DiscoveryInfo"];
            /** Items */
            items: components["schemas"]["SourceObject"][];
            /** Total */
            total: number;
        };
        /** SourcePatch */
        SourcePatch: {
            /** Allow Actions */
            allow_actions?: boolean | null;
            /** Config */
            config?: {
                [key: string]: unknown;
            } | null;
            /** Config Version */
            config_version: number;
            /** Credentials */
            credentials?: {
                [key: string]: string;
            } | null;
            /** Description */
            description?: string | null;
            /** If Updated At */
            if_updated_at?: string | null;
            /** Max Concurrency */
            max_concurrency?: number | null;
            /** Name */
            name?: string | null;
            /** Query Timeout Seconds */
            query_timeout_seconds?: number | null;
        };
        /** SourcesOut */
        SourcesOut: {
            /** Items */
            items: components["schemas"]["datafoundation__connect__source_projection__SourceOut"][];
            /** Total */
            total: number;
        };
        /** SpaceNode */
        SpaceNode: {
            /** Datasets */
            datasets: components["schemas"]["TreeDataset"][];
            /** Key */
            key: string;
            /** Kind */
            kind: string;
            /** Label */
            label: string;
        };
        /** SubjectInput */
        SubjectInput: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Type */
            type: string;
        };
        /** SuggestionOut */
        SuggestionOut: {
            /** Column Name */
            column_name: string | null;
            /** Confidence */
            confidence: number | null;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Current Value */
            current_value: unknown;
            dataset: components["schemas"]["DatasetRef"];
            /** Evidence */
            evidence: string;
            /**
             * Field
             * @enum {string}
             */
            field: "label" | "description" | "row_meaning" | "semantic_type" | "sensitivity";
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /**
             * Source
             * @enum {string}
             */
            source: "rule" | "model";
            /**
             * Status
             * @enum {string}
             */
            status: "pending" | "accepted" | "rejected" | "superseded";
            /** Suggested Value */
            suggested_value: unknown;
        };
        /** Suggestions */
        Suggestions: {
            /** Items */
            items: components["schemas"]["SuggestionOut"][];
            /** Total */
            total: number;
        };
        /** SummaryOut */
        SummaryOut: {
            by_lifecycle: components["schemas"]["LifecycleCounts"];
            /** Connectivity Failed */
            connectivity_failed: number;
            /** Discovery Stale */
            discovery_stale: number;
            /** Total */
            total: number;
        };
        /** Target */
        Target: {
            /** Id */
            id: string | null;
            /** Type */
            type: string;
        };
        /** TargetView */
        TargetView: {
            /** Id */
            id: string;
            /** Name */
            name: string;
            /** Type */
            type: string;
        };
        /** TestOut */
        TestOut: {
            /** Category */
            category: string;
            /**
             * Checked At
             * Format: date-time
             */
            checked_at: string;
            /** Latency Ms */
            latency_ms: number;
            /** Message */
            message: string;
            /** Ok */
            ok: boolean;
            /** Server Version */
            server_version: string;
            /** Warnings */
            warnings: string[];
        };
        /** TransformBody */
        TransformBody: {
            /** Columns */
            columns?: string[] | null;
            /** Format */
            format?: string | null;
            /**
             * Kind
             * @enum {string}
             */
            kind: "trim" | "upper" | "lower" | "parse_number" | "parse_date" | "timezone" | "split" | "value_map" | "concat";
            /** Map */
            map?: {
                [key: string]: components["schemas"]["JsonValue"];
            } | null;
            /** Separator */
            separator?: string | null;
            /** Timezone */
            timezone?: string | null;
        };
        /** TreeDataset */
        TreeDataset: {
            /** Api Only */
            api_only: boolean;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Kind */
            kind: string;
            /** Label */
            label: string;
            /** Name */
            name: string;
            /** Queryable */
            queryable: boolean;
        };
        /** TreeOut */
        TreeOut: {
            /** Spaces */
            spaces: components["schemas"]["SpaceNode"][];
        };
        /** TrialBody */
        TrialBody: {
            /** Credentials */
            credentials?: {
                [key: string]: string;
            };
            /** Endpoints */
            endpoints: string[];
            /** Params */
            params?: {
                [key: string]: {
                    [key: string]: unknown;
                };
            };
            /** Spec */
            spec: {
                [key: string]: unknown;
            };
        };
        /** TrialError */
        TrialError: {
            /** Code */
            code: string;
        };
        /** TrialOut */
        TrialOut: {
            /** Endpoint */
            endpoint: string;
            error?: components["schemas"]["TrialError"] | null;
            /** Ok */
            ok: boolean;
            /** Sample Fields */
            sample_fields: {
                [key: string]: string;
            }[];
        };
        /** TrialResponse */
        TrialResponse: {
            ai: components["schemas"]["AiMeta"];
            /** Results */
            results: components["schemas"]["TrialOut"][];
        };
        /** Update */
        Update: {
            /**
             * Agent Enabled
             * @default false
             */
            agent_enabled: boolean;
            /** Confirm Template */
            confirm_template: string;
            /** Description */
            description: string;
            /** Enabled */
            enabled: boolean;
            /** Expected Version */
            expected_version?: number | null;
            /**
             * Idempotency Key Template
             * @default
             */
            idempotency_key_template: string;
            /**
             * Irreversible
             * @default true
             */
            irreversible: boolean;
            /** Key */
            key: string;
            /** Max Affected Rows */
            max_affected_rows?: number | null;
            /** Name */
            name: string;
            /** Owner Id */
            owner_id?: string | null;
            /** Params Schema */
            params_schema: {
                [key: string]: unknown;
            };
            /**
             * Source Id
             * Format: uuid
             */
            source_id: string;
            /** Target */
            target: {
                [key: string]: unknown;
            };
            /**
             * Timeout Seconds
             * @default 10
             */
            timeout_seconds: number;
        };
        /** UploadResponse */
        UploadResponse: {
            /**
             * File Version Id
             * Format: uuid
             */
            file_version_id: string;
            /**
             * Job Id
             * Format: uuid
             */
            job_id: string;
        };
        /** UsageView */
        UsageView: {
            /** File Bytes Used */
            file_bytes_used: number | null;
            /** File Quota Bytes */
            file_quota_bytes: number | null;
            /**
             * File Usage Source
             * @default tenant_metadata
             * @constant
             */
            file_usage_source: "tenant_metadata";
            /** Lake Bytes Used */
            lake_bytes_used: number | null;
            /** Lake Enabled */
            lake_enabled: boolean;
            /** Lake Quota Bytes */
            lake_quota_bytes: number | null;
            /** Lake Table Count */
            lake_table_count: number | null;
            /** Lake Table Limit */
            lake_table_limit: number | null;
            /** Usage Updated At */
            usage_updated_at: string | null;
        };
        /** UserUsage */
        UserUsage: {
            /** Calls */
            calls: number;
            /** Input Tokens */
            input_tokens: number;
            /** Name */
            name: string | null;
            /** Output Tokens */
            output_tokens: number;
            /** Used */
            used: number;
            /** User Id */
            user_id: string | null;
        };
        /** ValidationError */
        ValidationError: {
            /** Context */
            ctx?: Record<string, never>;
            /** Input */
            input?: unknown;
            /** Location */
            loc: (string | number)[];
            /** Message */
            msg: string;
            /** Error Type */
            type: string;
        };
        /** ValuesInput */
        ValuesInput: {
            /** Value List */
            value_list: unknown[];
        };
        /** RunOut */
        datafoundation__actions__routes__RunOut: {
            action: components["schemas"]["ActionRef"];
            /** Affected Rows */
            affected_rows: number | null;
            /**
             * Channel
             * @enum {string}
             */
            channel: "web" | "agent";
            confirmed_by: components["schemas"]["Member"] | null;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            error: components["schemas"]["RunError"] | null;
            /**
             * Expires At
             * Format: date-time
             */
            expires_at: string;
            /** External Ref */
            external_ref: string | null;
            /** Finished At */
            finished_at: string | null;
            /** Http Status */
            http_status: number | null;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Params Masked */
            params_masked: {
                [key: string]: unknown;
            };
            /** Preview Affected Rows */
            preview_affected_rows: number | null;
            /** Previewable */
            previewable: boolean;
            requested_by: components["schemas"]["Member"];
            /** Response Excerpt */
            response_excerpt: string;
            /** Started At */
            started_at: string | null;
            /** Status */
            status: string;
            /** Trial */
            trial: boolean;
            /** Turn Id */
            turn_id: string | null;
        };
        /** SourceOut */
        datafoundation__connect__http__dataset_routes__SourceOut: {
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Key */
            key: string;
            /** Lifecycle */
            lifecycle: string;
            /** Name */
            name: string;
        };
        /** RunOut */
        datafoundation__connect__master_sync__routes__RunOut: {
            /** Created */
            created: number;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Duplicate Rows */
            duplicate_rows: number;
            /** Error Code */
            error_code: string;
            /** Error Message */
            error_message: string;
            /** Failed */
            failed: number;
            /** Finished At */
            finished_at: string | null;
            /** Full Reconcile */
            full_reconcile: boolean;
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Invalid Rows */
            invalid_rows: number;
            /** Job Id */
            job_id: string | null;
            /** Marked Deleted */
            marked_deleted: number;
            /**
             * Master Sync Id
             * Format: uuid
             */
            master_sync_id: string;
            /** Missing In Source */
            missing_in_source: number;
            /** Problems Count */
            problems_count: number;
            /** Requested By */
            requested_by: string | null;
            /** Sent */
            sent: number;
            /** Source Rows */
            source_rows: number;
            /** Started At */
            started_at: string | null;
            /**
             * Status
             * @enum {string}
             */
            status: "queued" | "running" | "succeeded" | "failed" | "canceled";
            /**
             * Trigger
             * @enum {string}
             */
            trigger: "schedule" | "manual" | "retry";
            /** Unchanged By Target */
            unchanged_by_target: number;
            /** Unchanged Skipped */
            unchanged_skipped: number;
            /** Updated */
            updated: number;
        };
        /** SourceOut */
        datafoundation__connect__source_projection__SourceOut: {
            /** Allow Actions */
            allow_actions: boolean;
            /** Circuit */
            circuit?: {
                [key: string]: unknown;
            } | null;
            /** Config */
            config: {
                [key: string]: unknown;
            };
            /**
             * Config Redacted
             * @default false
             */
            config_redacted: boolean;
            /** Config Version */
            config_version: number;
            connectivity: components["schemas"]["Connectivity"];
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Credentials */
            credentials: {
                [key: string]: components["schemas"]["CredentialOut"];
            };
            /** Description */
            description: string;
            discovery: components["schemas"]["Discovery"];
            /**
             * Id
             * Format: uuid
             */
            id: string;
            /** Key */
            key: string;
            /**
             * Lifecycle
             * @enum {string}
             */
            lifecycle: "draft" | "enabled" | "disabled";
            /** Max Concurrency */
            max_concurrency: number;
            /** My Actions */
            my_actions?: ("discover" | "manage")[];
            /** Name */
            name: string;
            /** Network */
            network: {
                [key: string]: unknown;
            };
            owner: components["schemas"]["Member"];
            /** Query Timeout Seconds */
            query_timeout_seconds: number;
            /** Type */
            type: string;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
        };
    };
    responses: never;
    parameters: never;
    requestBodies: never;
    headers: never;
    pathItems: never;
}
export type $defs = Record<string, never>;
export interface operations {
    list_runs_api_v1_action_runs_get: {
        parameters: {
            query?: {
                action_id?: string | null;
                status?: string | null;
                channel?: ("web" | "agent") | null;
                turn_id?: string | null;
                from?: string | null;
                to?: string | null;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RunsOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_run_api_v1_action_runs__id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["datafoundation__actions__routes__RunOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    cancel_action_api_v1_action_runs__id__cancel_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["datafoundation__actions__routes__RunOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    execute_action_api_v1_action_runs__id__execute_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ExecuteBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["datafoundation__actions__routes__RunOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_actions_api_v1_actions_get: {
        parameters: {
            query?: {
                source_id?: string | null;
                enabled?: boolean | null;
                agent_enabled?: boolean | null;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ActionsOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    create_action_api_v1_actions_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["Body"];
            };
        };
        responses: {
            /** @description Successful Response */
            201: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ActionOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_action_api_v1_actions__id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ActionOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    update_action_api_v1_actions__id__put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["Update"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ActionOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    delete_action_api_v1_actions__id__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    preview_action_api_v1_actions__id__preview_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["PreviewBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            201: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PreviewOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    create_api_draft_api_v1_ai_connect_api_spec_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["DraftBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DraftOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    try_api_draft_api_v1_ai_connect_api_spec_try_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["TrialBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["TrialResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_draft_api_v1_ai_drafts__id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DraftOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_settings_api_v1_ai_settings_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AiSettingsView"];
                };
            };
        };
    };
    put_settings_api_v1_ai_settings_put: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AiSettingsPatch"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AiSettingsView"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_usage_api_v1_ai_usage_get: {
        parameters: {
            query?: {
                days?: string;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AiUsageView"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    access_list_api_v1_audit_access_get: {
        parameters: {
            query: {
                from: string;
                to: string;
                principal_kind?: string | null;
                principal_id?: string | null;
                channel?: string | null;
                origin?: string | null;
                dataset_id?: string | null;
                status?: string | null;
                error_code?: string | null;
                turn_id?: string | null;
                request_id?: string | null;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AccessPage"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    access_detail_api_v1_audit_access__id__get: {
        parameters: {
            query?: {
                at?: string | null;
            };
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AccessDetail"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    export_audit_api_v1_audit_exports_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AccessExport"] | components["schemas"]["OperationExport"];
            };
        };
        responses: {
            /** @description Successful Response */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ExportResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    integrity_api_v1_audit_integrity_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["IntegrityView"];
                };
            };
        };
    };
    operation_list_api_v1_audit_operations_get: {
        parameters: {
            query: {
                from: string;
                to: string;
                actor_id?: string | null;
                action?: string | null;
                target?: string | null;
                outcome?: string | null;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["OperationPage"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    enqueue_catalog_api_v1_catalog_datasets__name__ai_describe_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                name: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    search_catalog_api_v1_catalog_search_get: {
        parameters: {
            query?: {
                q?: string;
                kinds?: string;
                limit?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SearchOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_suggestions_api_v1_catalog_suggestions_get: {
        parameters: {
            query?: {
                dataset_id?: string | null;
                status?: string;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Suggestions"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    decide_batch_api_v1_catalog_suggestions_decide_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["BatchBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["BatchOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    accept_suggestion_api_v1_catalog_suggestions__id__accept_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: {
            content: {
                "application/json": components["schemas"]["AcceptBody"] | null;
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SuggestionOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    reject_suggestion_api_v1_catalog_suggestions__id__reject_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SuggestionOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    catalog_tree_api_v1_catalog_tree_get: {
        parameters: {
            query?: {
                purpose?: "query";
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["TreeOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_datasets_api_v1_datasets_get: {
        parameters: {
            query?: {
                space?: string | null;
                kind?: ("federated" | "lake" | "api") | null;
                q?: string;
                quality_status?: ("ok" | "warn" | "failed" | "unknown") | null;
                owner_id?: string | null;
                limit?: number;
                offset?: number;
                sort?: string;
                stale?: ("true" | "false") | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DatasetList"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    register_dataset_api_v1_datasets_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["DatasetRegistration"];
            };
        };
        responses: {
            /** @description Successful Response */
            201: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RegisteredDataset"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_dataset_api_v1_datasets__id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DatasetDetail"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    delete_dataset_api_v1_datasets__id__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["DatasetDeleteBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    patch_dataset_api_v1_datasets__id__patch: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["DatasetPatch"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DatasetDetail"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    update_columns_api_v1_datasets__id__columns_patch: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ColumnsBody"] | components["schemas"]["RegisteredColumnsBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ColumnsOut"] | components["schemas"]["RegisteredColumnsOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    refresh_dataset_api_v1_datasets__id__refresh_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: {
            content: {
                "application/json": components["schemas"]["DirectRefreshBody"] | null;
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DatasetOut"] | components["schemas"]["DirectRefreshOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_exports_api_v1_exports_get: {
        parameters: {
            query?: {
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ExportList"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    submit_api_v1_exports_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ExportRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ExportResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    export_detail_api_v1_exports__export_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                export_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ExportResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    download_api_v1_exports__export_id__download_get: {
        parameters: {
            query?: {
                token?: string | null;
            };
            header?: never;
            path: {
                export_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    download_link_api_v1_exports__export_id__download_link_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                export_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["LinkResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    feature_list_api_v1_feature_grants_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
        };
    };
    feature_set_api_v1_feature_grants__role_key__put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                role_key: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["FeatureInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    view_api_v1_file_versions__id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["FileVersionResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    land_api_v1_file_versions__id__land_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["LandBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    reparse_api_v1_file_versions__id__reparse_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ReparseBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    grants_api_v1_grants_get: {
        parameters: {
            query?: {
                resource_type?: string | null;
                resource_ref?: string | null;
                subject_type?: string | null;
                subject_ref?: string | null;
                status?: string | null;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    grant_create_api_v1_grants_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GrantInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            201: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    grant_get_api_v1_grants__grant_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                grant_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    grant_update_api_v1_grants__grant_id__put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                grant_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GrantInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    grant_delete_api_v1_grants__grant_id__delete: {
        parameters: {
            query: {
                version: number;
            };
            header?: never;
            path: {
                grant_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    jobs_api_v1_jobs_get: {
        parameters: {
            query?: {
                mine?: boolean;
                kind?: string | null;
                status?: string | null;
                target_id?: string | null;
                from?: string | null;
                to?: string | null;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobsPage"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    job_detail_api_v1_jobs__id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobView"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    cancel_job_api_v1_jobs__id__cancel_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobView"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    graph_api_v1_lineage_graph_get: {
        parameters: {
            query: {
                node: string;
                direction?: "up" | "down" | "both";
                depth?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["GraphOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    master_sync_list_api_v1_master_syncs_get: {
        parameters: {
            query?: {
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MasterSyncList"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    master_sync_create_api_v1_master_syncs_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["MasterSyncInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            201: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MasterSyncOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    master_sync_capabilities_api_v1_master_syncs_capabilities_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MasterSyncCapabilities"];
                };
            };
        };
    };
    master_sync_get_api_v1_master_syncs__mapping_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                mapping_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MasterSyncOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    master_sync_update_api_v1_master_syncs__mapping_id__put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                mapping_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["MasterSyncUpdate"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MasterSyncOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    master_sync_delete_api_v1_master_syncs__mapping_id__delete: {
        parameters: {
            query?: {
                if_updated_at?: string | null;
            };
            header?: never;
            path: {
                mapping_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    master_sync_run_api_v1_master_syncs__mapping_id__run_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                mapping_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["RunInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RunCreatedOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    master_sync_runs_api_v1_master_syncs__mapping_id__runs_get: {
        parameters: {
            query?: {
                limit?: number;
                offset?: number;
            };
            header?: never;
            path: {
                mapping_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RunList"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    master_sync_problems_api_v1_master_syncs__mapping_id__runs__run_id__problems_csv_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                mapping_id: string;
                run_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "text/csv": string;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_me_api_v1_me_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Me"];
                };
            };
        };
    };
    self_permissions_api_v1_me_permissions_get: {
        parameters: {
            query?: {
                q?: string;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    self_explain_api_v1_me_permissions_explain_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["SelfExplainInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    notifications_api_v1_notifications_get: {
        parameters: {
            query?: {
                unread?: boolean;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["NotificationsPage"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    mark_read_api_v1_notifications_read_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ReadInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    catalog_api_v1_permission_catalog_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
        };
    };
    policy_explain_api_v1_policy_explain_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ExplainInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    execute_query_api_v1_queries_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["QueryInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["QueryResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    query_history_api_v1_queries_history_get: {
        parameters: {
            query?: {
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HistoryResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    cancel_query_api_v1_queries__query_id__cancel_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                query_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_limits_api_v1_settings_limits_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["LimitsView"];
                };
            };
        };
    };
    put_limits_api_v1_settings_limits_put: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["LimitInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["LimitsView"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    usage_api_v1_settings_usage_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["UsageView"];
                };
            };
        };
    };
    list_sources_api_v1_sources_get: {
        parameters: {
            query?: {
                lifecycle?: ("draft" | "enabled" | "disabled") | null;
                type?: string | null;
                q?: string;
                limit?: number;
                offset?: number;
                sort?: string;
                connectivity?: ("unknown" | "ok" | "failed") | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SourcesOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    create_source_api_v1_sources_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["SourceIn"];
            };
        };
        responses: {
            /** @description Successful Response */
            201: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["datafoundation__connect__source_projection__SourceOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    source_summary_api_v1_sources_summary_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SummaryOut"];
                };
            };
        };
    };
    test_draft_source_api_v1_sources_test_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["DraftTest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["TestOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_source_api_v1_sources__id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["datafoundation__connect__source_projection__SourceOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    delete_source_api_v1_sources__id__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["DeleteConfirm"];
            };
        };
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    patch_source_api_v1_sources__id__patch: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["SourcePatch"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["datafoundation__connect__source_projection__SourceOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    disable_source_api_v1_sources__id__disable_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ImpactConfirm"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["datafoundation__connect__source_projection__SourceOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    discover_source_api_v1_sources__id__discover_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DiscoveryAccepted"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    enable_source_api_v1_sources__id__enable_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["datafoundation__connect__source_projection__SourceOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    upload_api_v1_sources__id__files_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "multipart/form-data": {
                    /** Format: binary */
                    file: string;
                    /** @description JSON file parsing options */
                    options?: string;
                };
            };
        };
        responses: {
            /** @description Successful Response */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["UploadResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    source_impact_api_v1_sources__id__impact_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ImpactOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    objects_api_v1_sources__id__objects_get: {
        parameters: {
            query?: {
                q?: string;
                kind?: ("table" | "view" | "endpoint" | "sheet" | "csv") | null;
                include?: "columns" | null;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SourceObjects"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    sample_api_v1_sources__id__objects__object_id__sample_get: {
        parameters: {
            query?: {
                limit?: number;
            };
            header?: never;
            path: {
                id: string;
                object_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SampleOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    test_saved_source_api_v1_sources__id__test_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                id: string;
            };
            cookie?: never;
        };
        requestBody?: {
            content: {
                "application/json": components["schemas"]["SavedTest"] | null;
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["TestOut"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    connection_api_v1_system_connection_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ConnectionView"];
                };
            };
        };
    };
    attribute_list_api_v1_user_attributes_get: {
        parameters: {
            query?: {
                limit?: number;
                offset?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    attribute_create_api_v1_user_attributes_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AttributeInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            201: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    attribute_delete_api_v1_user_attributes__aid__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                aid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    attribute_update_api_v1_user_attributes__aid__patch: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                aid: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AttributePatch"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    attribute_import_api_v1_user_attributes__aid__import_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                aid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    attribute_values_api_v1_user_attributes__aid__values_get: {
        parameters: {
            query?: {
                q?: string;
                limit?: number;
                offset?: number;
            };
            header?: never;
            path: {
                aid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    attribute_value_set_api_v1_user_attributes__aid__values__user_id__put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                aid: string;
                user_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ValuesInput"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    attribute_value_delete_api_v1_user_attributes__aid__values__user_id__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                aid: string;
                user_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
}
