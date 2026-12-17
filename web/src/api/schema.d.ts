// 由 gen-api 生成,勿手改。输入 src/api/openapi.json 的 SHA-256:caeb3b00c42de22627f8a8bd9e2b61ffc23c9acd30cdc7fdbea2a6485942e4a7
export interface paths {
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
}
export type webhooks = Record<string, never>;
export interface components {
    schemas: {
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
    };
    responses: never;
    parameters: never;
    requestBodies: never;
    headers: never;
    pathItems: never;
}
export type $defs = Record<string, never>;
export interface operations {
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
}
