import { createContext, useContext, useState } from 'react';
import type { ReactElement, ReactNode } from 'react';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { takeDraft } from '../../shared/draftStore';
import { restoreTabs } from './model';
import type { SqlTab } from './model';

type DatasetDraft = Pick<components['schemas']['DatasetRead'], 'space' | 'name' | 'full_name' | 'api_only' | 'my_actions'>;
export type SqlWorkspaceSnapshot = { tabs: SqlTab[]; active: string; next: number };
export type SqlWorkspace = {
  ensure: () => SqlWorkspaceSnapshot;
  save: (value: SqlWorkspaceSnapshot) => void;
  canOpenDataset: (dataset: DatasetDraft) => boolean;
  openDataset: (dataset: DatasetDraft) => 'opened' | 'full' | 'unavailable';
};
const Workspace = createContext<SqlWorkspace | null>(null);
const LOGICAL_PART = /^[a-z][a-z0-9_]{0,62}$/;

function copy(value: SqlWorkspaceSnapshot): SqlWorkspaceSnapshot {
  return { tabs: value.tabs.map(({ id, sql }) => ({ id, sql })), active: value.active, next: value.next };
}

function createWorkspace(tenant: string, user: string, enabled: boolean): SqlWorkspace {
  // This instance retains editor text only. Results and server permissions stay
  // in their existing owners; no additional browser storage or API is used.
  let snapshot: SqlWorkspaceSnapshot | null = null;
  let pendingSql: string | null = null;
  function withDraft(current: SqlWorkspaceSnapshot, sql: string): SqlWorkspaceSnapshot {
    const first = current.tabs[0];
    if (current.tabs.length === 1 && first?.sql === '') {
      return { ...current, tabs: [{ id: first.id, sql }], active: first.id };
    }
    const id = String(current.next);
    return { tabs: [...current.tabs, { id, sql }], active: id, next: current.next + 1 };
  }
  function ensure(): SqlWorkspaceSnapshot {
    if (snapshot === null) {
      // Do not consume an SSO draft merely because another page is mounted.
      const restored = enabled ? restoreTabs(takeDraft(tenant, user, 'sql')) : [];
      const tabs = restored.length ? restored : [{ id: '1', sql: '' }];
      snapshot = { tabs, active: tabs[0]?.id ?? '1', next: tabs.length + 1 };
      if (pendingSql !== null) {
        if (tabs.length < 10) snapshot = withDraft(snapshot, pendingSql);
        pendingSql = null;
      }
    }
    return copy(snapshot);
  }
  function canOpenDataset(dataset: DatasetDraft): boolean {
    return enabled && typeof dataset === 'object' && dataset !== null
      && typeof dataset.space === 'string' && typeof dataset.name === 'string'
      && typeof dataset.full_name === 'string' && dataset.api_only === false
      && Array.isArray(dataset.my_actions) && dataset.my_actions.every((action) => typeof action === 'string')
      && dataset.my_actions.includes('query') && LOGICAL_PART.test(dataset.space) && LOGICAL_PART.test(dataset.name)
      && dataset.full_name === dataset.space + '.' + dataset.name;
  }
  return {
    ensure,
    save(value) { if (enabled) snapshot = copy(value); },
    canOpenDataset,
    openDataset(dataset) {
      if (!canOpenDataset(dataset)) return 'unavailable';
      const sql = 'SELECT * FROM "' + dataset.space + '"."' + dataset.name + '" LIMIT 100;';
      if (snapshot === null) {
        // The real Console restores SSO text before deciding whether room
        // remains. Browsing/clicking the catalog never consumes that storage.
        pendingSql = sql;
        return 'opened';
      }
      if (snapshot.tabs.length >= 10) return 'full';
      snapshot = withDraft(snapshot, sql);
      return 'opened';
    },
  };
}

function ScopedWorkspace({ tenant, user, enabled, children }: {
  tenant: string; user: string; enabled: boolean; children: ReactNode;
}): ReactElement {
  const [workspace] = useState(() => createWorkspace(tenant, user, enabled));
  return <Workspace.Provider value={workspace}>{children}</Workspace.Provider>;
}

/** Each App lifetime owns its editor memory; an identity/SQL-access change discards it. */
export function SqlWorkspaceProvider({ children }: { children: ReactNode }): ReactElement {
  const { me } = useSession();
  const enabled = me.features.includes('df.sql.use');
  return <ScopedWorkspace key={JSON.stringify([me.tenant.id, me.user.id, enabled])}
    tenant={me.tenant.id} user={me.user.id} enabled={enabled}>{children}</ScopedWorkspace>;
}

export function useSqlWorkspace(): SqlWorkspace | null {
  return useContext(Workspace);
}
