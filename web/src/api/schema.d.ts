// 由 gen-api 生成,勿手改。输入 src/api/openapi.json 的 SHA-256:559bcf3d28ddcd7439b2cc660154d5ca1833558c1b495c5a2e6e4935c764cb07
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
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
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
            source: components["schemas"]["SourceOut"];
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
        /** FeatureInput */
        FeatureInput: {
            /** Features */
            features: string[];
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
        /** JobResponse */
        JobResponse: {
            /**
             * Job Id
             * Format: uuid
             */
            job_id: string;
        };
        /** LandBody */
        LandBody: {
            /** Sheets */
            sheets: components["schemas"]["SheetChoice"][];
            /**
             * Write Mode
             * @default replace
             * @enum {string}
             */
            write_mode: "replace" | "append";
        };
        /** LimitsInput */
        LimitsInput: {
            /** Max Rows */
            max_rows?: number | null;
            /** Timeout Seconds */
            timeout_seconds?: number | null;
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
        /** PreviewBody */
        PreviewBody: {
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
        /** Ref */
        Ref: {
            /** Ref */
            ref?: string | null;
            /** Type */
            type: string;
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
        /** RunError */
        RunError: {
            /** Code */
            code: string;
            /** Message */
            message: string;
        };
        /** RunOut */
        RunOut: {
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
        /** RunsOut */
        RunsOut: {
            /** Items */
            items: components["schemas"]["RunOut"][];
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
        /** SourceOut */
        SourceOut: {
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
                    "application/json": components["schemas"]["RunOut"];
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
                    "application/json": components["schemas"]["RunOut"];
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
                    "application/json": components["schemas"]["RunOut"];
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
                    "application/json": components["schemas"]["DatasetOut"];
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
                "application/json": components["schemas"]["ColumnsBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ColumnsOut"];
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
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DatasetOut"];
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
