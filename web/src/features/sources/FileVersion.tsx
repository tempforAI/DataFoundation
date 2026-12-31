import { Alert, Button, Card, Checkbox, Input, List, Modal, Space, Tag, Typography } from 'antd';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useParams } from 'react-router';
import { ApiError, request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { CsvReparseDialog } from './CsvReparseDialog';
import { CsvTextLanding, readTextLandingColumns } from './CsvTextLanding';
import type { TextLandingColumn } from './CsvTextLanding';
import { csvReparseChanged, readCsvReparseOptions } from './csvReparse';
import type { CsvReparseOptions } from './csvReparse';
import { XlsxReparseDialog } from './XlsxReparseDialog';
import { buildXlsxReparse, matchesXlsxReparse, readXlsxReparse } from './xlsxReparse';
import type { XlsxReparse, XlsxReparseOptions } from './xlsxReparse';
import { landingPlan, parsedSheet } from './fileLanding';
import type { Source } from './types';

type FileVersionResult = components['schemas']['FileVersionResponse'];
type Choice = components['schemas']['SheetChoice'];
type Receipt = { id: string | null; sourceId: string; previous: FileVersionResult; uncertain: boolean };
type TextLandingDraft = { file: FileVersionResult; generation: number; jobId: string; column: TextLandingColumn };
type ReparseReceipt = { id: string | null; sourceId: string; previous: FileVersionResult; uncertain: boolean; notReady?: boolean } & (
  { format: 'csv'; options: CsvReparseOptions } |
  { format: 'xlsx'; options: XlsxReparseOptions; selection: XlsxReparse }
);
type FileRequest = { data: FileVersionResult | null; error: unknown; busy: boolean; retry: () => void };
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const nonempty = (value: unknown): value is string => typeof value === 'string' && value.trim() !== '';
function hasUploadIdentity(file: FileVersionResult): boolean {
  return typeof file.sha256 === 'string' && /^[0-9a-f]{64}$/i.test(file.sha256)
    && Number.isSafeInteger(file.size_bytes) && file.size_bytes >= 0;
}

export function FileVersion(): ReactElement {
  const { id = '' } = useParams();
  const { me } = useSession();
  const scope = JSON.stringify([id, me.tenant?.id ?? '', me.user?.id ?? '',
    me.deployment.tier, me.deployment.worker, me.features.includes('df.source.manage')]);
  return <FileVersionScope key={scope} id={id} />;
}

function FileVersionScope({ id }: { id: string }): ReactElement {
  const result = useRequest<FileVersionResult>('/file-versions/' + encodeURIComponent(id));
  const response = result.data;
  const currentSource = response && UUID.test(id) && typeof response.id === 'string'
    && UUID.test(response.id) && response.id.toLowerCase() === id.toLowerCase()
    && typeof response.source_id === 'string' && UUID.test(response.source_id) ? response.source_id.toLowerCase() : '';
  const [knownSource, setKnownSource] = useState('');
  const [submittedSource, rememberSubmittedSource] = useState<string | null>(null);
  if (currentSource && (!submittedSource || submittedSource === currentSource)
    && currentSource !== knownSource) setKnownSource(currentSource);
  // A temporary failed/invalid response does not erase a receipt or reopen submission.
  // Keep a submitted operation tied to its original source. A contradictory read
  // must not reset the receipt and expose another source's columns as this result.
  return <FileVersionState key={submittedSource || currentSource || knownSource} id={id}
    result={result} rememberSubmittedSource={rememberSubmittedSource} />;
}

function FileVersionState({ id, result, rememberSubmittedSource }: {
  id: string; result: FileRequest; rememberSubmittedSource: (value: string | null) => void;
}): ReactElement {
  const { me } = useSession();
  const response = result.data;
  const file = response && UUID.test(id) && typeof response.id === 'string' && UUID.test(response.id) &&
    response.id.toLowerCase() === id.toLowerCase()
    && typeof response.source_id === 'string' && UUID.test(response.source_id) ? response : null;
  const sourceId = file && typeof file.source_id === 'string' && UUID.test(file.source_id) ? file.source_id : undefined;
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const sourceForRead = receipt?.sourceId ?? sourceId;
  const source = useRequest<Source>(sourceForRead ? '/sources/' + encodeURIComponent(sourceForRead) : null);
  const activeSource = useRef(sourceId);
  useLayoutEffect(() => { activeSource.current = sourceId; }, [sourceId]);
  const [choices, setChoices] = useState<Record<string, string>>({});
  const [preview, setPreview] = useState<Choice[] | null>(null);
  const [textDraft, setTextDraft] = useState<TextLandingDraft | null>(null);
  const [readGeneration, setReadGeneration] = useState(0);
  const [textRefused, setTextRefused] = useState(false);
  const [waiting, setWaiting] = useState<{ previous: FileVersionResult | null } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<FileVersionResult | null>(null);
  const [reparse, setReparse] = useState<ReparseReceipt | null>(null);
  const alive = useRef(false);
  const submitting = useRef(false);
  useLayoutEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const refreshing = waiting !== null && result.data === waiting.previous && result.error === null;
  const retryFile = result.retry;
  const retry = useCallback(() => {
    setPreview(null);
    // Retain a chosen correction as stale; a refresh must not silently submit inferred types.
    setReadGeneration((value) => value + 1);
    setTextRefused(false);
    setEditing(null);
    // A retry keeps useRequest's old data. Freeze that response until a new response arrives.
    setWaiting({ previous: response });
    retryFile();
  }, [response, retryFile]);
  const status = file?.status;
  useEffect(() => {
    if (!status || !['uploaded', 'pending', 'parsing', 'landing'].includes(status)
      || refreshing || result.busy || result.error !== null) return;
    let timer: number | undefined;
    const schedule = (): void => {
      if (timer !== undefined) window.clearTimeout(timer);
      timer = undefined;
      if (!document.hidden) {
        timer = window.setTimeout(() => {
          timer = undefined;
          if (!document.hidden) retry();
        }, 2000);
      }
    };
    schedule();
    document.addEventListener('visibilitychange', schedule);
    return () => {
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', schedule);
    };
  }, [status, retry, refreshing, result.busy, result.error]);
  const hasIdentity = nonempty(me.tenant?.id) && nonempty(me.user?.id);
  const manages = Boolean(sourceId && source.data && source.data.id === sourceId
    && me.features.includes('df.source.manage') && source.data.my_actions?.includes('manage'));
  const supported = Boolean(file && file.status === 'ready' && file.original_deleted_at === null
    && (file.format === 'csv' || file.format === 'xlsx')
    && source.data?.type === 'file' && ['draft', 'enabled'].includes(source.data.lifecycle));
  const canWrite = hasIdentity && manages && supported && me.deployment.tier === 1
    && me.deployment.worker === true && !busy && receipt === null && !refreshing
    && !result.busy && result.error === null && !source.busy && source.error === null
    && editing === null && reparse === null && !textRefused;
  const storedOptions = file ? readCsvReparseOptions(file.options) : null;
  const reparseBase = Boolean(file && hasIdentity && manages && source.data?.type === 'file'
    && ['draft', 'enabled'].includes(source.data.lifecycle) && file.format === 'csv'
    && ['ready', 'failed'].includes(file.status) && file.original_deleted_at === null
    && typeof file.job_id === 'string' && UUID.test(file.job_id)
    && me.deployment.tier === 1 && me.deployment.worker === true
    && !busy && receipt === null && reparse === null && !refreshing
    && !result.busy && result.error === null && !source.busy && source.error === null
    && storedOptions !== null && !textRefused);
  const xlsxSelection = file?.format === 'xlsx' ? readXlsxReparse(file.options, file.sheets) : null;
  const xlsxReparseBase = Boolean(file && hasIdentity && manages && source.data?.type === 'file'
    && ['draft', 'enabled'].includes(source.data.lifecycle) && file.format === 'xlsx'
    && file.status === 'ready' && file.original_deleted_at === null && hasUploadIdentity(file)
    && typeof file.job_id === 'string' && UUID.test(file.job_id)
    && me.deployment.tier === 1 && me.deployment.worker === true
    && !busy && receipt === null && reparse === null && !refreshing
    && !result.busy && result.error === null && !source.busy && source.error === null
    && xlsxSelection !== null && !textRefused);
  const editingCurrent = editing !== null && editing === file && reparseBase && Object.keys(choices).length === 0;
  const xlsxEditingCurrent = editing !== null && editing === file && xlsxReparseBase
    && Object.keys(choices).length === 0;
  const otherReparseSource = Boolean(reparse && sourceId && sourceId.toLowerCase() !== reparse.sourceId.toLowerCase());
  const matchedReparse = Boolean(reparse?.id && file && response !== reparse.previous
    && sourceId?.toLowerCase() === reparse.sourceId.toLowerCase()
    && typeof file.job_id === 'string' && UUID.test(file.job_id)
    && file.job_id.toLowerCase() === reparse.id.toLowerCase());
  const newCsvPreview = Boolean(reparse?.format === 'csv' && matchedReparse && file?.status === 'ready' && file.format === 'csv'
    && !refreshing && !result.busy && result.error === null && !source.busy && source.error === null
    && hasIdentity && manages && source.data?.type === 'file'
    && ['draft', 'enabled'].includes(source.data.lifecycle) && file?.original_deleted_at === null
    && me.deployment.tier === 1 && me.deployment.worker === true
    && storedOptions !== null && !csvReparseChanged(reparse.options, storedOptions));
  const newXlsxPreview = Boolean(reparse?.format === 'xlsx' && matchedReparse && file?.status === 'ready'
    && file.format === 'xlsx' && !refreshing && !result.busy && result.error === null
    && !source.busy && source.error === null && hasIdentity && manages && source.data?.type === 'file'
    && ['draft', 'enabled'].includes(source.data.lifecycle) && file.original_deleted_at === null
    && me.deployment.tier === 1 && me.deployment.worker === true
    && hasUploadIdentity(file) && file.size_bytes === reparse.previous.size_bytes
    && file.sha256.toLowerCase() === reparse.previous.sha256.toLowerCase()
    && matchesXlsxReparse(reparse.selection, reparse.options, file.options, file.sheets));
  const newPreview = newCsvPreview || newXlsxPreview;
  const landingConflict = Boolean(receipt && response !== null
    && (!file || sourceId?.toLowerCase() !== receipt.sourceId.toLowerCase()));
  const matchedLanding = Boolean(receipt?.id && file && response !== receipt.previous
    && sourceId?.toLowerCase() === receipt.sourceId.toLowerCase()
    && typeof file.job_id === 'string' && UUID.test(file.job_id)
    && file.job_id.toLowerCase() === receipt.id.toLowerCase()
    && !busy && !refreshing && !result.busy && result.error === null
    && !source.busy && source.error === null && hasIdentity && manages
    && typeof me.tenant?.id === 'string' && UUID.test(me.tenant.id)
    && typeof me.user?.id === 'string' && UUID.test(me.user.id)
    && source.data?.type === 'file' && ['draft', 'enabled'].includes(source.data.lifecycle)
    && file.original_deleted_at === null && me.deployment.tier === 1 && me.deployment.worker === true);
  const csvParseDetails = file?.error_details;
  const csvParseAdvice = Boolean(file?.status === 'failed' && file.error_code === 'file_parse_failed'
    && (file.format === 'csv' || file.format === null)
    && typeof file.job_id === 'string' && UUID.test(file.job_id)
    && typeof csvParseDetails === 'object' && csvParseDetails !== null && !Array.isArray(csvParseDetails)
    && Reflect.ownKeys(csvParseDetails).length === 1 && Object.hasOwn(csvParseDetails, 'csv_parse_reason')
    && csvParseDetails.csv_parse_reason === 'inconsistent_columns'
    && typeof me.tenant?.id === 'string' && UUID.test(me.tenant.id)
    && typeof me.user?.id === 'string' && UUID.test(me.user.id)
    && source.data?.type === 'file' && typeof source.data.id === 'string' && UUID.test(source.data.id)
    && sourceId?.toLowerCase() === source.data.id.toLowerCase()
    && !busy && !refreshing && !result.busy && result.error === null && error === null
    && !source.busy && source.error === null && editing === null && receipt === null
    && (reparse === null || (reparse.format === 'csv' && !reparse.uncertain && !reparse.notReady
      && matchedReparse && file.format === 'csv' && storedOptions !== null
      && !csvReparseChanged(reparse.options, storedOptions))));
  const csvSheet = file?.format === 'csv' && Array.isArray(file.sheets) && file.sheets.length === 1
    ? file.sheets[0] : undefined;
  const truncatedCells = file?.status === 'ready' && csvSheet?.name === 'CSV'
    && csvSheet.hidden === false && parsedSheet(csvSheet)
    && typeof csvSheet.rows === 'number' && Number.isSafeInteger(csvSheet.rows) && csvSheet.rows >= 0
    && typeof csvSheet.cols === 'number' && Number.isSafeInteger(csvSheet.cols) && csvSheet.cols > 0
    && Array.isArray(csvSheet.columns) && csvSheet.columns.length === csvSheet.cols
    && typeof csvSheet.truncated_cells === 'number' && Number.isSafeInteger(csvSheet.truncated_cells)
    && csvSheet.truncated_cells > 0 && csvSheet.truncated_cells <= csvSheet.rows * csvSheet.cols
    && typeof me.tenant?.id === 'string' && UUID.test(me.tenant.id)
    && typeof me.user?.id === 'string' && UUID.test(me.user.id)
    && source.data?.type === 'file' && typeof source.data.id === 'string' && UUID.test(source.data.id)
    && sourceId?.toLowerCase() === source.data.id.toLowerCase()
    && !busy && !refreshing && !result.busy && result.error === null && error === null
    && !source.busy && source.error === null && editing === null && reparse === null && receipt === null
    ? csvSheet.truncated_cells : null;
  const textColumns = file ? readTextLandingColumns(file) : null;
  const textBase = file !== null && textColumns !== null
    && typeof file.job_id === 'string' && UUID.test(file.job_id)
    && typeof me.tenant?.id === 'string' && UUID.test(me.tenant.id)
    && typeof me.user?.id === 'string' && UUID.test(me.user.id);
  const textCurrent = textDraft !== null && textBase && file === textDraft.file
    && readGeneration === textDraft.generation && file.job_id === textDraft.jobId
    && textColumns?.some((column) => column.name === textDraft.column.name
      && column.logicalType === textDraft.column.logicalType) === true;
  const basicPlan = file ? landingPlan(file, choices) : { sheets: [], error: null };
  const plan = textDraft === null || basicPlan.error !== null ? basicPlan
    : textCurrent && basicPlan.sheets.length === 1 && basicPlan.sheets[0]?.name === 'CSV'
      ? { sheets: [{ ...basicPlan.sheets[0], column_overrides: { [textDraft.column.name]: { type: 'string' } } }], error: null }
      : { sheets: [], error: '请重新核对文本校正选择后再预览落地。' };
  const previewCurrent = preview !== null && canWrite && plan.error === null
    && JSON.stringify(preview) === JSON.stringify(plan.sheets);
  function change(next: Record<string, string>): void {
    setPreview(null);
    setChoices(next);
    // Unselecting the sheet or explicitly clearing the landing draft also clears its correction.
    if (!Object.hasOwn(next, 'CSV')) setTextDraft(null);
  }
  function changeText(name: string | null): void {
    if (!canWrite) return;
    if (name === null) { setPreview(null); setTextDraft(null); return; }
    const column = textColumns?.find((item) => item.name === name);
    if (!textBase || !file || typeof file.job_id !== 'string' || !column || !Object.hasOwn(choices, 'CSV')) return;
    setPreview(null);
    setTextDraft({ file, generation: readGeneration, jobId: file.job_id, column });
  }
  async function confirm(): Promise<void> {
    if (!previewCurrent || !file || !sourceId || plan.sheets.length === 0 || submitting.current) return;
    const textJobId = textDraft !== null && textCurrent ? textDraft.jobId : null;
    if (textDraft !== null && textJobId === null) return;
    submitting.current = true;
    setPreview(null);
    setBusy(true);
    setError(null);
    rememberSubmittedSource(sourceId.toLowerCase());
    setReceipt({ id: null, sourceId, previous: file, uncertain: false });
    let job: { job_id?: unknown } | null;
    try {
      job = await request<{ job_id?: unknown } | null>('POST',
        '/file-versions/' + encodeURIComponent(id) + '/land',
        { body: textJobId === null ? { sheets: plan.sheets, write_mode: 'replace' }
          : { sheets: plan.sheets, write_mode: 'replace', expected_preview_job_id: textJobId } });
    } catch (err) {
      if (alive.current) {
        if (activeSource.current?.toLowerCase() === sourceId.toLowerCase()
          && err instanceof ApiError && err.status === 409 && err.code === 'dataset_name_taken') {
          rememberSubmittedSource(null);
          setReceipt(null);
          setError(err);
        } else if (activeSource.current?.toLowerCase() === sourceId.toLowerCase() && textJobId !== null
          && err instanceof ApiError && err.status === 409 && err.code === 'file_version_not_ready'
          && typeof err.details === 'object' && err.details !== null && !Array.isArray(err.details)
          && Object.hasOwn(err.details, 'limit') && (err.details as Record<string, unknown>).limit === 'preview_changed') {
          rememberSubmittedSource(null);
          setReceipt(null);
          setTextRefused(true);
        } else {
          setReceipt({ id: null, sourceId, previous: file, uncertain: true });
        }
      }
      return;
    } finally {
      submitting.current = false;
      if (alive.current) setBusy(false);
    }
    if (!alive.current) return;
    const jobId = job?.job_id;
    setReceipt({ id: typeof jobId === 'string' && UUID.test(jobId)
      && typeof file.job_id === 'string' && UUID.test(file.job_id)
      && jobId.toLowerCase() !== file.job_id.toLowerCase() ? jobId : null,
      sourceId, previous: file, uncertain: false });
    retry();
  }
  async function confirmReparse(options: CsvReparseOptions): Promise<void> {
    if (!editingCurrent || !file || !sourceId || storedOptions === null
      || !csvReparseChanged(storedOptions, options) || submitting.current) return;
    submitting.current = true;
    setEditing(null);
    setPreview(null);
    setError(null);
    setBusy(true);
    rememberSubmittedSource(sourceId.toLowerCase());
    setReparse({ format: 'csv', id: null, sourceId, previous: file, options, uncertain: false });
    try {
      const job = await request<{ job_id?: unknown } | null>('POST',
        '/file-versions/' + encodeURIComponent(id) + '/reparse', { body: { options } });
      if (!alive.current) return;
      const jobId = job?.job_id;
      setReparse({ format: 'csv', id: typeof jobId === 'string' && UUID.test(jobId)
        && typeof file.job_id === 'string' && jobId.toLowerCase() !== file.job_id.toLowerCase() ? jobId : null,
        sourceId, previous: file, options, uncertain: false });
      retry();
    } catch (err) {
      if (alive.current) {
        const notReady = err instanceof ApiError && err.status === 409 && err.code === 'file_version_not_ready';
        setReparse({ format: 'csv', id: null, sourceId, previous: file, options, uncertain: !notReady, notReady });
      }
    } finally {
      submitting.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function confirmXlsxReparse(options: XlsxReparseOptions): Promise<void> {
    if (!xlsxEditingCurrent || !file || !sourceId || xlsxSelection === null || submitting.current) return;
    const submitted = buildXlsxReparse(xlsxSelection, options.sheets);
    if (submitted === null) return;
    submitting.current = true;
    setEditing(null);
    setPreview(null);
    setError(null);
    setBusy(true);
    rememberSubmittedSource(sourceId.toLowerCase());
    setReparse({ format: 'xlsx', id: null, sourceId, previous: file, options: submitted,
      selection: xlsxSelection, uncertain: false });
    try {
      const job = await request<{ job_id?: unknown } | null>('POST',
        '/file-versions/' + encodeURIComponent(id) + '/reparse', { body: { options: submitted } });
      if (!alive.current) return;
      const jobId = job?.job_id;
      setReparse({ format: 'xlsx', id: typeof jobId === 'string' && UUID.test(jobId)
        && typeof file.job_id === 'string' && jobId.toLowerCase() !== file.job_id.toLowerCase() ? jobId : null,
        sourceId, previous: file, options: submitted, selection: xlsxSelection, uncertain: false });
      retry();
    } catch (err) {
      if (alive.current) {
        const notReady = err instanceof ApiError && err.status === 409 && err.code === 'file_version_not_ready';
        setReparse({ format: 'xlsx', id: null, sourceId, previous: file, options: submitted,
          selection: xlsxSelection, uncertain: !notReady, notReady });
      }
    } finally {
      submitting.current = false;
      if (alive.current) setBusy(false);
    }
  }
  function viewReparse(): void {
    if (!newPreview) return;
    setChoices({});
    setPreview(null);
    rememberSubmittedSource(null);
    setReparse(null);
  }
  return <Space direction="vertical" style={{ width: '100%' }}>
    {sourceId && !landingConflict && <Link to={'/sources/' + encodeURIComponent(sourceId)}>返回数据源</Link>}
    <Typography.Title level={2}>文件解析与落地</Typography.Title>
    {response !== null && file === null && !landingConflict && <Alert type="warning" message="文件版本与当前地址不一致，请刷新核对。"
      action={<Button onClick={retry}>刷新</Button>} />}
    {result.error !== null && <RequestError error={result.error} retry={retry} />}
    {error !== null && <RequestError error={error} />}
    {textRefused && <Alert type="warning" message="本次文本校正未受理：预览已变化。请刷新后重新选择列。"
      action={<Button disabled={busy} onClick={retry}>刷新后重新选择文本列</Button>} />}
    {landingConflict && <Alert type="warning" message="返回的文件版本或来源与本次落地提交不一致。请刷新核对，请勿重复提交。"
      action={<Button disabled={busy} onClick={retry}>刷新</Button>}
      description={<Link to="/tasks">在任务中心核对</Link>} />}
    {receipt !== null && !landingConflict && <Alert type={busy ? 'info' : receipt.id ? 'success' : 'warning'}
      message={busy ? '正在提交落地任务，请勿重复提交。' : receipt.uncertain
        ? '未能确认落地是否受理，请在任务中心核对，请勿重复提交。'
        : receipt.id ? '已提交落地任务，请在任务中心核对执行结果。'
          : '提交回执缺少有效任务编号，请在任务中心核对，请勿重复提交。'}
      description={<Space direction="vertical">
        {!busy && matchedLanding && receipt.id && <Typography.Text>{'任务编号：' + receipt.id}</Typography.Text>}
        {!busy && (matchedLanding && receipt.id
          ? <Link to={'/tasks?job=' + encodeURIComponent(receipt.id)}>在任务中心查看落地进度</Link>
          : <Link to="/tasks">在任务中心核对</Link>)}
      </Space>} />}
    {otherReparseSource && <Alert type="warning"
      message="返回的文件来源与提交时不一致。请核对文件来源；未显示本次预览，也不会重新提交。" />}
    {reparse !== null && !otherReparseSource && <Alert type={reparse.id ? 'info' : busy ? 'info' : 'warning'}
      message={busy ? '正在提交重新解析，请勿重复提交。' : reparse.id
        ? '已提交重新解析任务，尚不能把旧结构作为本次预览。'
        : reparse.notReady ? '本次重新解析未受理：文件版本或前序任务尚未就绪。'
        : reparse.uncertain ? '未能确认重新解析是否受理，请在任务中心核对，请勿重复提交。'
          : '重新解析回执缺少有效任务编号，请在任务中心核对，请勿重复提交。'}
      description={<Space direction="vertical">
        {!busy && !reparse.id && !reparse.notReady && <Link to="/tasks">在任务中心核对</Link>}
        {!busy && reparse.notReady && <Button onClick={() => { rememberSubmittedSource(null); setReparse(null); retry(); }}>刷新后重新核对选项</Button>}
        {reparse.id && <Link to={'/tasks?job=' + encodeURIComponent(reparse.id)}>在任务中心查看重新解析进度</Link>}
        {matchedReparse && file?.status === 'failed' && <Typography.Text>本次重新解析未完成，旧结构不会作为本次结果展示。</Typography.Text>}
        {reparse.id && !newPreview && <Typography.Text>请刷新文件核对本次任务；不会自动重新提交或落地。</Typography.Text>}
        {newPreview && <Button onClick={viewReparse}>查看本次预览</Button>}
      </Space>} />}
    <Loading busy={result.busy || refreshing}>{file && !landingConflict && <>
      <Card title={file.file_name}><Space wrap><Tag>{file.status}</Tag>
        <Typography.Text>{file.format ?? '待识别'} · {file.size_bytes} 字节</Typography.Text>
        {reparse === null && file.format === 'csv' && typeof file.encoding === 'string' && file.encoding.trim() !== '' && <Typography.Text>编码：{file.encoding}</Typography.Text>}
        <Button disabled={busy} onClick={retry}>刷新</Button>
      </Space></Card>
      {reparse === null && file.error_code && <Alert type="warning" message={'解析未完成：' + file.error_code} />}
      {csvParseAdvice && <Alert type="warning" message="解析时，后续记录的列数多于首条有效记录。请核对分隔符；如果开头有说明行，也请核对需要跳过的记录数。" />}
      {truncatedCells !== null && <Alert type="warning" showIcon
        message={'正文中有 ' + truncatedCells + ' 个单元格已截短（每格最多 32,767 字符）'} />}
      {reparse === null && <Card title="工作表结构"><List dataSource={file.sheets} renderItem={(sheet) => {
        const name = typeof sheet.name === 'string' ? sheet.name : '';
        if (!name) return null;
        const available = parsedSheet(sheet);
        const columns = Array.isArray(sheet.columns) ? sheet.columns : [];
        return <List.Item><Space direction="vertical" style={{ width: '100%' }}>
          <Space><Typography.Text strong>{name}</Typography.Text>{sheet.hidden === true && <Tag>隐藏工作表</Tag>}
            {typeof sheet.rows === 'number' && <Tag>{sheet.rows} 行</Tag>}
            {typeof sheet.cols === 'number' && Number.isSafeInteger(sheet.cols) && sheet.cols >= 0 && <Tag>{sheet.cols} 列</Tag>}</Space>
          <Space wrap>{columns.flatMap((col: unknown) => {
            if (typeof col !== 'object' || col === null || !('name' in col) || typeof col.name !== 'string') return [];
            const logicalType = 'logical_type' in col && typeof col.logical_type === 'string' && col.logical_type
              ? col.logical_type : 'type' in col && typeof col.type === 'string' ? col.type : '';
            return [<Tag key={col.name}>{col.name}{logicalType && ' · ' + logicalType}</Tag>];
          })}</Space>
          {manages && file.status === 'ready' && available && <Space>
            <Checkbox checked={Object.hasOwn(choices, name)} disabled={!canWrite} onChange={(event) => change(event.target.checked
              ? { ...choices, [name]: '' } : Object.fromEntries(Object.entries(choices).filter(([key]) => key !== name)))}>选择落地</Checkbox>
            {Object.hasOwn(choices, name) && <Input aria-label={'逻辑表名 ' + name} value={choices[name]} disabled={!canWrite}
              placeholder="逻辑表名（例如 orders）" onChange={(event) => change({ ...choices, [name]: event.target.value })} />}
          </Space>}
        </Space></List.Item>;
      }} /></Card>}
      {manages && file.status === 'ready' && receipt === null && reparse === null
        && (textDraft !== null || (textBase && textColumns !== null && textColumns.length > 0 && Object.hasOwn(choices, 'CSV')))
        && <Card title="首次落地文本校正"><CsvTextLanding columns={textBase ? textColumns : null}
          selected={textDraft?.column.name ?? null} stale={textDraft !== null && !textCurrent}
          disabled={!canWrite} onChange={changeText} /></Card>}
      {file.format === 'csv' && manages && <Card title="CSV 重新解析"><Space direction="vertical">
        {storedOptions === null && <Alert type="info" message="保存的 CSV 解析选项不完整或不受支持，当前仅可查看。" />}
        {Object.keys(choices).length > 0 && <Alert type="info" message="已有落地草稿。请先手工清除，再修改解析选项。"
          action={<Button disabled={busy || reparse !== null} onClick={() => change({})}>清除落地草稿</Button>} />}
        <Button disabled={!reparseBase || editing !== null || Object.keys(choices).length > 0}
          onClick={() => { setPreview(null); setEditing(file); }}>修改解析选项</Button>
      </Space></Card>}
      {file.format === 'xlsx' && manages && <Card title="XLSX 重新解析"><Space direction="vertical">
        {xlsxSelection === null && <Alert type="info" message="保存的 XLSX 解析选项或工作表清单无法核对，当前仅可查看。" />}
        {Object.keys(choices).length > 0 && <Alert type="info" message="已有落地草稿。请先手工清除，再改选解析工作表。"
          action={<Button disabled={busy || reparse !== null} onClick={() => change({})}>清除落地草稿</Button>} />}
        <Button disabled={!xlsxReparseBase || editing !== null || Object.keys(choices).length > 0}
          onClick={() => { setPreview(null); setEditing(file); }}>改选解析工作表</Button>
      </Space></Card>}
      {editing !== null && !editingCurrent && !xlsxEditingCurrent && <Alert type="info" message="文件信息已变化，请关闭旧修改并重新核对。"
        action={<Button onClick={() => setEditing(null)}>关闭旧修改</Button>} />}
      {editingCurrent && editing !== null && <CsvReparseDialog stored={editing.options} onCancel={() => setEditing(null)}
        onRefresh={retry} onConfirm={(options) => { void confirmReparse(options); }} />}
      {xlsxEditingCurrent && xlsxSelection !== null && <XlsxReparseDialog before={xlsxSelection}
        onCancel={() => setEditing(null)} onRefresh={retry}
        onConfirm={(options) => { void confirmXlsxReparse(options); }} />}
      {manages && file.status === 'ready' && <>
        {!canWrite && receipt === null && <Alert type="info" message="当前条件仅可查看。落地需要档位 1、可用工作进程、完整当前身份及本数据源管理权限，且原文件未删除。" />}
        {plan.error && <Alert type="warning" message={plan.error} />}
        {Object.keys(choices).length > 0 && <Button disabled={busy} onClick={() => change({})}>清除全部选择</Button>}
        <Button type="primary" disabled={!canWrite || plan.sheets.length === 0 || plan.error !== null}
          onClick={() => setPreview(plan.sheets)}>预览落地</Button>
      </>}
      {previewCurrent && <Modal open title="确认工作表落地" onCancel={() => setPreview(null)} footer={<Space>
        <Button onClick={retry}>刷新并重新核对</Button>
        <Button onClick={() => setPreview(null)}>返回</Button>
        <Button type="primary" disabled={!canWrite} loading={busy} onClick={() => { void confirm(); }}>确认提交</Button>
      </Space>}>
        <Alert type="info" message="仅提交以下完整清单；目标名已存在时将由服务端拒绝，不会覆盖已有数据。" />
        <ul aria-label="工作表落地映射">{preview.map((choice) => <li key={choice.name}>{choice.name} → {'raw.' + choice.table_name}</li>)}</ul>
        {textCurrent && textDraft !== null && <ul aria-label="列类型校正"><li>
          {textDraft.column.name + ' · ' + textDraft.column.logicalType + ' → 文本（string）'}
        </li></ul>}
      </Modal>}
    </>}</Loading>
  </Space>;
}
