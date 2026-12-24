// 由 gen-api 生成,勿手改。输入 src/api/openapi.json 的 SHA-256:97e6dda6ed9ba4b8186ccde51c08920ff94054e33026a8eb61adebc2235988de
export interface paths {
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
        /** FeatureInput */
        FeatureInput: {
            /** Features */
            features: string[];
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
        /** Ref */
        Ref: {
            /** Ref */
            ref?: string | null;
            /** Type */
            type: string;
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
