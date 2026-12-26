import { useEffect } from 'react';
import { useRequest } from '../../shared/useRequest';
import { WORK_CHANGED } from './workModel';
import type { Jobs,Notifications } from './workModel';
/** Parent shell may mount this once; null means not available, never guessed zero. */
export function useWorkCounts():{running:number|null;unread:number|null;refresh:()=>void} {
 const jobs=useRequest<Jobs>('/jobs?mine=true&status=running&limit=1');
 const notes=useRequest<Notifications>('/notifications?unread=true&limit=1');
 const refreshJobs=jobs.retry,refreshNotes=notes.retry;
 useEffect(()=>{const refresh=()=>{refreshJobs();refreshNotes();};const timer=window.setInterval(refresh,60_000);window.addEventListener(WORK_CHANGED,refresh);return()=>{window.clearInterval(timer);window.removeEventListener(WORK_CHANGED,refresh);};},[refreshJobs,refreshNotes]);
 return {running:jobs.error===null?jobs.data?.total??null:null,unread:notes.error===null?notes.data?.unread_count??null:null,refresh:()=>{refreshJobs();refreshNotes();}};
}
