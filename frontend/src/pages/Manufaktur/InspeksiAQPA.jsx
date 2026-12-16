import { useCallback, useEffect, useState } from 'react'
import {
  Alert, Button, Card, Col, DatePicker, Dropdown, Form, Input, InputNumber, message, Modal,
  Row, Select, Space, Table, Typography,
} from 'antd'
import {
  AuditOutlined, DownloadOutlined, EditOutlined, ExperimentOutlined, EyeOutlined,
  PrinterOutlined, ReloadOutlined,
} from '@ant-design/icons'
import dayjs from 'dayjs'
import api from '../../api/client'
import { exportRowsToXLS } from '../../utils/exportXls'
import {
  HYDROTEST_FIELDS, HYDROTEST_FORM_FIELDS, KONSESI_FIELDS,
  KONSESI_FORM_FIELDS, MANUAL_FIELDS,
} from './QC'

const { RangePicker } = DatePicker
const { Search } = Input
const { Text } = Typography
const DEFAULT_PAGE_SIZE = 20
const getCurrentMonthRange = () => [dayjs().startOf('month'), dayjs().endOf('month')]
const COLUMNS = [
  { key: 'no_po', title: 'No. Pembelian (PO)', width: 165 },
  { key: 'no_spk', title: 'No. SPK GTE', width: 175 },
  { key: 'tgl_po', title: 'Tgl. Pembelian', type: 'date', width: 120 },
  { key: 'tgl_ekspetasi', title: 'Tgl. Ekspetasi', type: 'date', width: 120 },
  { key: 'no_pr', title: 'No. PR', width: 155 },
  { key: 'tgl_pr', title: 'Tgl. PR', type: 'date', width: 110 },
  { key: 'tgl_target_pr', title: 'Tgl. Target PR', type: 'date', width: 125 },
  { key: 'vendor_no', title: 'Kode Vendor', width: 120 },
  { key: 'vendor', title: 'Vendor', width: 220 },
  { key: 'no_barang', title: 'No. Barang', width: 165 },
  { key: 'deskripsi_barang', title: 'Deskripsi Barang', width: 300 },
  { key: 'qty', title: 'Qty Pesanan', type: 'number', width: 110 },
  { key: 'uom', title: 'Satuan', width: 85 },
  { key: 'no_so', title: 'No. SO Terkait', width: 155 },
  { key: 'no_penerimaan', title: 'No. Penerimaan', width: 155 },
  { key: 'tgl_penerimaan', title: 'Tgl. Penerimaan', type: 'date', width: 125 },
]
const formatDate = value => value && dayjs(value).isValid() ? dayjs(value).format('DD/MM/YYYY') : '-'
const formatNumber = value => Number(value || 0).toLocaleString('id-ID', { maximumFractionDigits: 4 })
const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]))
const previewTh = { border: '1px solid #444', padding: '5px 4px', whiteSpace: 'nowrap' }
const previewTd = { border: '1px solid #444', padding: '5px 4px', verticalAlign: 'middle' }
const INSPECTION_FIELDS = [
  { key: 'tanggal_qc', label: 'Tahun / Bulan / Tanggal', type: 'ymd' },
  ...MANUAL_FIELDS.filter(field => ![
    'tahun', 'bulan', 'tanggal', 'qty_prod_vs_order_status', 'qty_prod_vs_check_status',
  ].includes(field.key)).map(field => field.key === 'qty_produksi'
    ? { ...field, key: 'qty_pesanan', label: 'Qty Pesanan', type: 'number', calculated: true }
    : field),
]
const INSPECTION_DATA_FIELDS = INSPECTION_FIELDS.map(field => field.key).filter(key => key !== 'tanggal_qc')
const getQcDate = record => {
  const month = Number(record?.bulan)
  if (!record?.tahun || !month || !record?.tanggal) return ''
  return `${record.tahun}-${String(month).padStart(2, '0')}-${String(record.tanggal).padStart(2, '0')}`
}
const calculations = (draft, record) => {
  const qty = Number(draft.qty_cek) || 0
  const ok = Number(draft.hasil_ok) || 0
  const ng = Number(draft.hasil_ng) || 0
  return {
    ...draft,
    qty_pesanan: record?.qty ?? 0,
    eksternal_internal: String(record?.no_po || '').trim() ? 'External' : 'Internal',
    ok_pct: qty ? ok / qty * 100 : 0,
    ng_pct: qty ? ng / qty * 100 : 0,
    non_cek_pct: qty ? ng / qty * 100 : 0,
    qc_status: ok === qty && ok !== 0 ? '100% Good' : ng === qty && ng !== 0 ? 'NG 100%' : 'NG Partial',
    ng_assessment_pct: draft.hasil_ng !== '' && draft.hasil_ng != null
      && String(draft.dept_assessment || 'QC').toUpperCase() !== 'QC' ? 100 : 0,
  }
}

export default function InspeksiAQPA() {
  const [rows, setRows] = useState([])
  const [loading, setLoading] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [connected, setConnected] = useState(true)
  const [portalMessage, setPortalMessage] = useState('')
  const [search, setSearch] = useState('')
  const [dateRange, setDateRange] = useState(getCurrentMonthRange)
  const [pagination, setPagination] = useState({ current: 1, pageSize: DEFAULT_PAGE_SIZE, total: 0 })
  const [previewPo, setPreviewPo] = useState('')
  const [previewType, setPreviewType] = useState('incoming')
  const [previewRows, setPreviewRows] = useState([])
  const [previewLoading, setPreviewLoading] = useState(false)
  const [editingRow, setEditingRow] = useState(null)
  const [inspectionDraft, setInspectionDraft] = useState({})
  const [savingInspection, setSavingInspection] = useState(false)
  const [concessionRow, setConcessionRow] = useState(null)
  const [concessionDraft, setConcessionDraft] = useState({})
  const [savingConcession, setSavingConcession] = useState(false)
  const [hydrotestRow, setHydrotestRow] = useState(null)
  const [hydrotestDraft, setHydrotestDraft] = useState({})
  const [savingHydrotest, setSavingHydrotest] = useState(false)

  const fetchRows = useCallback(async (page = 1, pageSize = DEFAULT_PAGE_SIZE, searchValue = search, dates = dateRange) => {
    setLoading(true)
    try {
      const params = { offset: (page - 1) * pageSize, limit: pageSize }
      if (searchValue) params.search = searchValue
      if (dates?.[0]) params.date_from = dates[0].format('YYYY-MM-DD')
      if (dates?.[1]) params.date_to = dates[1].format('YYYY-MM-DD')
      const response = await api.get('/api/qc/inspeksi-aqpa', { params, timeout: 90000 })
      setConnected(response.data.portal_connected !== false)
      setPortalMessage(response.data.portal_message || '')
      setRows(response.data.data || [])
      setPagination({ current: page, pageSize, total: Number(response.data.total || 0) })
    } catch (error) {
      setConnected(false)
      setRows([])
      message.error(error.response?.data?.message || (error.code === 'ECONNABORTED'
        ? 'Pengambilan data AQPA terlalu lama. Coba muat ulang beberapa saat lagi.'
        : 'Gagal mengambil data Inspeksi AQPA'))
    } finally { setLoading(false) }
  }, [search, dateRange])

  useEffect(() => { fetchRows() }, [fetchRows])

  const fetchAllRows = async (searchValue = search, dates = dateRange) => {
    const result = []
    let sourceOffset = 0
    let sourceTotal = null
    const limit = 100
    while (sourceTotal === null || sourceOffset < sourceTotal) {
      const params = { offset: sourceOffset, limit }
      if (searchValue) params.search = searchValue
      if (dates?.[0]) params.date_from = dates[0].format('YYYY-MM-DD')
      if (dates?.[1]) params.date_to = dates[1].format('YYYY-MM-DD')
      const response = await api.get('/api/qc/inspeksi-aqpa', { params, timeout: 90000 })
      const batch = response.data.data || []
      result.push(...batch)
      const count = Number(response.data.source_count ?? batch.length)
      sourceTotal = Number(response.data.source_total ?? response.data.total ?? 0)
      if (count <= 0) break
      sourceOffset += count
    }
    return result
  }

  const loadPurchaseOrder = async (record, type = 'incoming') => {
    const noPo = String(record.no_po || '').trim()
    setPreviewType(type)
    if (!noPo) {
      setPreviewRows([record])
      setPreviewPo('(tanpa No. PO)')
      return
    }
    setPreviewPo(noPo)
    setPreviewRows([])
    setPreviewLoading(true)
    try {
      const allRows = await fetchAllRows(noPo, null)
      const exact = allRows.filter(row => String(row.no_po || '').trim() === noPo)
      setPreviewRows(exact.length ? exact : [record])
    } catch (error) {
      message.error(error.response?.data?.message || 'Gagal memuat semua item pada PO ini')
      setPreviewPo('')
    } finally { setPreviewLoading(false) }
  }

  const handleExport = () => exportRowsToXLS({
    fetchRows: () => fetchAllRows(),
    columns: COLUMNS.map(({ key, title, type }) => ({ key, label: title, type })),
    filename: 'Inspeksi_AQPA_Pembelian', sheetName: 'Inspeksi AQPA', message,
    setExporting, loadingText: 'Mengambil seluruh data pembelian AQPA...',
    auditModule: 'qc', auditDescription: 'Export seluruh pembelian AQPA', useWorkbook: true,
  })

  const openInspection = record => {
    setEditingRow(record)
    const draft = Object.fromEntries(INSPECTION_DATA_FIELDS.map(key => [key, record[key] ?? '']))
    draft.qty_pesanan = record.qty ?? 0
    draft.tanggal_qc = getQcDate(record)
    draft.eksternal_internal = String(record.no_po || '').trim() ? 'External' : 'Internal'
    draft.dept_assessment = draft.dept_assessment || 'QC'
    setInspectionDraft(draft)
  }

  const saveInspection = async () => {
    if (!editingRow) return
    const qtyCek = Number(inspectionDraft.qty_cek) || 0
    const ok = Number(inspectionDraft.hasil_ok) || 0
    const ng = Number(inspectionDraft.hasil_ng) || 0
    if (ok + ng > qtyCek) return message.error('Jumlah Hasil OK dan Hasil NG tidak boleh melebihi Qty Cek')
    setSavingInspection(true)
    try {
      const payload = calculations(inspectionDraft, editingRow)
      const selectedDate = payload.tanggal_qc ? dayjs(payload.tanggal_qc) : null
      delete payload.tanggal_qc
      payload.tahun = selectedDate?.isValid() ? selectedDate.year() : ''
      payload.bulan = selectedDate?.isValid() ? selectedDate.format('MMMM') : ''
      payload.tanggal = selectedDate?.isValid() ? selectedDate.date() : ''
      await api.put('/api/qc/inspeksi-aqpa/manual', { item_id: editingRow.id, ...payload })
      message.success('Data inspeksi AQPA berhasil disimpan')
      setEditingRow(null)
      await fetchRows(pagination.current, pagination.pageSize)
    } catch (error) { message.error(error.response?.data?.message || 'Gagal menyimpan inspeksi AQPA') }
    finally { setSavingInspection(false) }
  }

  const saveManualSubset = async (record, draft, fields, successText, setSaving, close) => {
    setSaving(true)
    try {
      const payload = Object.fromEntries(fields.map(field => [field.key, draft[field.key] ?? '']))
      await api.put('/api/qc/inspeksi-aqpa/manual', { item_id: record.id, ...payload })
      message.success(successText)
      close()
      await fetchRows(pagination.current, pagination.pageSize)
    } catch (error) { message.error(error.response?.data?.message || 'Gagal menyimpan data AQPA') }
    finally { setSaving(false) }
  }

  const openConcession = record => {
    setConcessionRow(record)
    setConcessionDraft(Object.fromEntries(KONSESI_FIELDS.map(field => [field.key, record[field.key] ?? ''])))
  }
  const saveConcession = () => concessionRow && saveManualSubset(
    concessionRow, concessionDraft, KONSESI_FIELDS, 'Data Form Konsesi berhasil disimpan',
    setSavingConcession, () => setConcessionRow(null),
  )
  const openHydrotest = record => {
    setHydrotestRow(record)
    setHydrotestDraft(Object.fromEntries(HYDROTEST_FIELDS.map(field => [field.key, record[field.key] ?? ''])))
  }
  const saveHydrotest = () => hydrotestRow && saveManualSubset(
    hydrotestRow, hydrotestDraft, HYDROTEST_FIELDS, 'Data Form Hydrotest berhasil disimpan',
    setSavingHydrotest, () => setHydrotestRow(null),
  )

  const renderInspectionField = field => {
    const formula = calculations(inspectionDraft, editingRow)
    const value = field.calculated ? formula[field.key] : inspectionDraft[field.key]
    if (field.type === 'number') {
      const resultCount = ['hasil_ok', 'hasil_ng'].includes(field.key)
      const other = Number(inspectionDraft[field.key === 'hasil_ok' ? 'hasil_ng' : 'hasil_ok']) || 0
      return <InputNumber style={{ width: '100%' }} min={0} max={resultCount ? Math.max(0, (Number(inspectionDraft.qty_cek) || 0) - other) : undefined} disabled={field.calculated} value={value === '' ? null : Number(value)} onChange={next => setInspectionDraft(draft => ({ ...draft, [field.key]: next ?? '' }))} />
    }
    if (field.type === 'percent') return <InputNumber style={{ width: '100%' }} disabled value={Number(value) || 0} formatter={number => `${number}%`} />
    if (field.type === 'ymd' || field.type === 'date') return <DatePicker style={{ width: '100%' }} format="DD/MM/YYYY" value={value ? dayjs(value) : null} onChange={next => setInspectionDraft(draft => ({ ...draft, [field.key]: next ? next.format('YYYY-MM-DD') : '' }))} />
    if (field.type === 'select') return <Select allowClear value={value || undefined} options={(field.options || []).map(option => ({ value: option, label: option }))} onChange={next => setInspectionDraft(draft => ({ ...draft, [field.key]: next || '' }))} />
    if (field.type === 'textarea') return <Input.TextArea rows={3} value={value || ''} onChange={event => setInspectionDraft(draft => ({ ...draft, [field.key]: event.target.value }))} />
    return <Input disabled={field.calculated} value={value || ''} onChange={event => setInspectionDraft(draft => ({ ...draft, [field.key]: event.target.value }))} />
  }

  const renderConcessionField = field => field.type === 'readonly-number' ? (
    <InputNumber style={{ width: '100%' }} value={concessionRow?.hasil_ng === '' || concessionRow?.hasil_ng == null ? null : Number(concessionRow.hasil_ng)} disabled />
  ) : field.type === 'date' ? (
    <DatePicker style={{ width: '100%' }} format="DD/MM/YYYY" value={concessionDraft[field.key] ? dayjs(concessionDraft[field.key]) : null} onChange={next => setConcessionDraft(draft => ({ ...draft, [field.key]: next ? next.format('YYYY-MM-DD') : '' }))} />
  ) : field.type === 'textarea' ? (
    <Input.TextArea rows={3} value={concessionDraft[field.key] || ''} onChange={event => setConcessionDraft(draft => ({ ...draft, [field.key]: event.target.value }))} />
  ) : <Input value={concessionDraft[field.key] || ''} onChange={event => setConcessionDraft(draft => ({ ...draft, [field.key]: event.target.value }))} />

  const renderHydrotestField = field => {
    if (field.type === 'readonly-number') return <InputNumber style={{ width: '100%' }} value={Number(hydrotestRow?.qty) || 0} disabled />
    if (field.type === 'readonly-text') return <Input value={hydrotestRow?.uom || ''} disabled />
    if (field.type === 'number') return <InputNumber style={{ width: '100%' }} value={hydrotestDraft[field.key] === '' ? null : Number(hydrotestDraft[field.key])} onChange={next => setHydrotestDraft(draft => ({ ...draft, [field.key]: next ?? '' }))} />
    if (field.type === 'select') return <Select allowClear value={hydrotestDraft[field.key] || undefined} options={(field.options || []).map(option => ({ value: option, label: option }))} onChange={next => setHydrotestDraft(draft => ({ ...draft, [field.key]: next || '' }))} />
    return <Input value={hydrotestDraft[field.key] || ''} onChange={event => setHydrotestDraft(draft => ({ ...draft, [field.key]: event.target.value }))} />
  }

  const previewTotals = previewRows.reduce((totals, record) => {
    ;['qty', 'qty_cek', 'hasil_ok', 'hasil_ng', 'ng_material', 'ng_dimensional', 'ng_visual', 'ng_marking'].forEach(key => {
      totals[key] += Number(record[key]) || 0
    })
    return totals
  }, { qty: 0, qty_cek: 0, hasil_ok: 0, hasil_ng: 0, ng_material: 0, ng_dimensional: 0, ng_visual: 0, ng_marking: 0 })
  const reportDate = previewRows.map(getQcDate).find(Boolean) || dayjs().format('YYYY-MM-DD')
  const reportDateLabel = dayjs(reportDate).format('DD-MMM-YY')
  const signatureDateLabel = dayjs(reportDate).format('ddd, DD/MM/YYYY')
  const qcReportNo = `FG-QC-${dayjs().format('YYMMDD')}-01`
  const reportPics = [...new Set(previewRows.map(record => record.checked_by).filter(Boolean))].join(', ')

  const printPreview = () => {
    const cell = value => value === '' || value == null ? '-' : esc(value)
    const tableRows = previewRows.map((record, index) => `<tr><td>${index + 1}</td><td>${cell(record.no_barang)}</td><td class="description">${cell(record.deskripsi_barang)}</td><td>${cell(record.qty)}</td><td>${cell(record.qty_cek)}</td><td>${cell(record.hasil_ok)}</td><td>${cell(record.hasil_ng)}</td><td>${cell(record.ok_pct)}${record.ok_pct === '' || record.ok_pct == null ? '' : '%'}</td><td>${cell(record.ng_pct)}${record.ng_pct === '' || record.ng_pct == null ? '' : '%'}</td><td>${cell(record.ng_material)}</td><td>${cell(record.ng_dimensional)}</td><td>${cell(record.ng_visual)}</td><td>${cell(record.ng_marking)}</td><td>${cell(record.qc_method)}</td><td class="description">${cell(record.catatan)}</td></tr>`).join('')
    const totalPctOk = previewTotals.qty_cek ? previewTotals.hasil_ok / previewTotals.qty_cek * 100 : 0
    const totalPctNg = previewTotals.qty_cek ? previewTotals.hasil_ng / previewTotals.qty_cek * 100 : 0
    const incoming = previewType === 'incoming'
    const reportTitle = incoming ? 'REPORT QC - INCOMING - GRP' : 'REPORT QC - OUTGOING - GRP'
    const inspectionDocNo = incoming ? previewPo : '0'
    const referenceNo = incoming ? previewPo : '0'
    const footer = `<tr class="total"><td colspan="3">TOTAL</td><td>${esc(formatNumber(previewTotals.qty))}</td><td>${esc(formatNumber(previewTotals.qty_cek))}</td><td>${esc(formatNumber(previewTotals.hasil_ok))}</td><td>${esc(formatNumber(previewTotals.hasil_ng))}</td><td>${esc(totalPctOk)}%</td><td>${esc(totalPctNg)}%</td><td>${esc(formatNumber(previewTotals.ng_material))}</td><td>${esc(formatNumber(previewTotals.ng_dimensional))}</td><td>${esc(formatNumber(previewTotals.ng_visual))}</td><td>${esc(formatNumber(previewTotals.ng_marking))}</td><td colspan="2"></td></tr>`
    const logoUrl = `${window.location.origin}/aqpa-report-logo.jpeg`
    const win = window.open('', '_blank', 'width=1200,height=800')
    if (!win) return message.error('Izinkan pop-up browser untuk mencetak pratinjau')
    win.document.write(`<!doctype html><html><head><meta charset="utf-8"><title>${reportTitle}</title><style>
      @page{size:A4 landscape;margin:12mm 12mm 15mm}*{box-sizing:border-box}body{font:9px Arial,sans-serif;color:#111;margin:0}header{position:relative;min-height:26mm;padding-top:2mm}header img{position:absolute;left:0;top:0;width:33mm;height:auto}h2{text-align:center;font-size:14px;margin:2mm 0 5mm}.meta{display:grid;grid-template-columns:1.2fr 1fr;gap:2mm 8mm;margin:0 0 4mm 2mm}.meta div{display:grid;grid-template-columns:38mm 4mm 1fr;line-height:1.45}.meta b{font-weight:400}.meta .value{font-weight:600}table{border-collapse:collapse;width:100%;table-layout:fixed;font-size:7px}th,td{border:1px solid #444;padding:2px 3px;text-align:center;vertical-align:middle;overflow-wrap:anywhere}th{background:#e9eee1;font-weight:bold}.description{text-align:left}.total{background:#e9eee1;font-weight:bold}thead{display:table-header-group}tfoot{display:table-row-group}.bottom{display:grid;grid-template-columns:1.2fr 1fr;gap:10mm;margin-top:5mm;break-inside:avoid}.note{border:1px solid #444;min-height:36mm;padding:3mm}.signatures{display:grid;grid-template-columns:repeat(3,1fr);align-self:start}.signatures section{border:1px solid #444;margin-left:-1px;text-align:center}.signatures strong{display:block;border-bottom:1px solid #444;padding:1px}.signatures .space{height:16mm}.signatures p{text-align:left;margin:1mm 2px}.doc-footer{position:fixed;bottom:-10mm;left:0;right:0;display:flex;justify-content:space-between;font-size:7px}.doc-footer .pages:after{content:counter(page) "/" counter(pages)}@media screen{body{padding:12mm}.doc-footer{display:none}}
      </style></head><body><header><img src="${logoUrl}"><h2>${reportTitle}</h2><div class="meta"><div><b>Inspection Doc No.</b><span>:</span><span class="value">${esc(inspectionDocNo)}</span></div><div><b>QC Report No</b><span>:</span><span class="value">${esc(qcReportNo)}</span></div><div><b>Inspection Date</b><span>:</span><span class="value">${esc(reportDateLabel)}</span></div><div><b>Reference</b><span>:</span><span class="value">${esc(referenceNo)}</span></div><div><b>PIC</b><span>:</span><span class="value">${esc(reportPics || '-')}</span></div></div></header><table><thead><tr><th rowspan="2" style="width:4%">Item</th><th rowspan="2" style="width:10%">Kode Barang</th><th rowspan="2" style="width:20%">Deskripsi Produk</th><th rowspan="2" style="width:5%">Qty</th><th rowspan="2" style="width:5%">Qty Cek</th><th colspan="2">QC Result</th><th colspan="2">% Result</th><th colspan="4">NG Category</th><th rowspan="2" style="width:8%">QC Method</th><th rowspan="2" style="width:12%">Catatan</th></tr><tr><th>OK</th><th>NG</th><th>OK</th><th>NG</th><th>Material</th><th>Dimensional</th><th>Visual</th><th>Marking</th></tr></thead><tbody>${tableRows}${footer}</tbody></table><div class="bottom"><div class="note">Note :<br>${esc(previewRows[0]?.note_admin || previewRows[0]?.catatan || 'Metode pengambilan sampling berdasarkan SOP QC Outgoing (QAC/G03)')}</div><div class="signatures"><section><strong>Inspected by</strong><strong>QC Inspector</strong><div class="space"></div><p>Name : ${esc(reportPics || '')}</p><p>Date : ${esc(signatureDateLabel)}</p></section><section><strong>Prepared by</strong><strong>QC Admin</strong><div class="space"></div><p>Name :</p><p>Date : ${esc(signatureDateLabel)}</p></section><section><strong>Reviewed by</strong><strong>QC Leader/Supervisor</strong><div class="space"></div><p>Name :</p><p>Date : ${esc(signatureDateLabel)}</p></section></div></div><div class="doc-footer"><span>FO-QAC-SWG-01 Rev.1<br>Berlaku Mulai: 03-Feb-2026</span><span class="pages">Halaman : </span></div><script>window.onload=()=>{const logo=document.querySelector('header img');logo.onload=()=>window.print();if(logo.complete)window.print()}</script></body></html>`)
    win.document.close()
  }

  const actionColumn = {
    title: 'Aksi', key: 'actions', fixed: 'right', width: 340,
    render: (_, record) => <Space wrap size={[4, 4]}>
      <Dropdown.Button size="small" onClick={() => loadPurchaseOrder(record, 'incoming')} menu={{ items: [
        { key: 'incoming', label: 'Incoming', onClick: () => loadPurchaseOrder(record, 'incoming') },
        { key: 'outgoing', label: 'Outgoing', onClick: () => loadPurchaseOrder(record, 'outgoing') },
      ] }} trigger={['click']}>
        <span><EyeOutlined /> Pratinjau</span>
      </Dropdown.Button>
      <Button size="small" type="primary" icon={<EditOutlined />} onClick={() => openInspection(record)}>Inspeksi</Button>
      <Button size="small" icon={<AuditOutlined />} onClick={() => openConcession(record)}>Konsesi</Button>
      <Button size="small" icon={<ExperimentOutlined />} onClick={() => openHydrotest(record)}>Hydrotest</Button>
    </Space>,
  }

  return <>
    <Card
      title={<span><AuditOutlined style={{ marginRight: 8, color: '#1a73e8' }} />Inspeksi AQPA</span>}
      extra={<Space wrap>
        <RangePicker value={dateRange} format="DD/MM/YYYY" allowClear onChange={next => { const dates = next || [null, null]; setDateRange(dates); fetchRows(1, pagination.pageSize, search, dates) }} />
        <Search allowClear value={search} placeholder="Cari PO, PR, vendor, barang..." onChange={event => setSearch(event.target.value)} onSearch={value => fetchRows(1, pagination.pageSize, value.trim(), dateRange)} style={{ width: 275 }} />
        <Button icon={<ReloadOutlined />} onClick={() => fetchRows(pagination.current, pagination.pageSize)}>Muat Ulang</Button>
        <Button type="primary" icon={<DownloadOutlined />} loading={exporting} onClick={handleExport}>Export XLS</Button>
      </Space>}
    >
      {(!connected || portalMessage) && <Alert type="warning" showIcon style={{ marginBottom: 16 }} message="Sumber data pembelian AQPA bermasalah" description={portalMessage || 'Periksa konfigurasi API key integrasi antara backend GTE dan backend AQPA.'} />}
      <Table
        rowKey="id" size="small" loading={loading}
        columns={[...COLUMNS.map(column => ({
          title: column.title, dataIndex: column.key, key: column.key, width: column.width,
          fixed: column.key === 'no_po' ? 'left' : undefined,
          sorter: ['no_po', 'no_pr', 'vendor', 'no_barang'].includes(column.key) ? (a, b) => String(a[column.key] || '').localeCompare(String(b[column.key] || ''), 'id') : undefined,
          render: value => value === null || value === undefined || value === '' ? '-' : column.type === 'date' ? formatDate(value) : column.type === 'number' ? formatNumber(value) : String(value),
        })), actionColumn]}
        dataSource={rows} scroll={{ x: 2850, y: 560 }}
        pagination={{ current: pagination.current, pageSize: pagination.pageSize, total: pagination.total, showSizeChanger: true, pageSizeOptions: ['10', '20', '50', '100'], showTotal: total => `${total.toLocaleString('id-ID')} baris item pembelian`, onChange: (page, pageSize) => fetchRows(page, pageSize) }}
      />
    </Card>

    <Modal title={`Pratinjau QC ${previewType === 'incoming' ? 'Incoming' : 'Outgoing'} — ${previewPo}`} open={Boolean(previewPo)} onCancel={() => setPreviewPo('')} width={1180} destroyOnClose footer={<Space><Button type="primary" icon={<PrinterOutlined />} onClick={printPreview} disabled={previewLoading || !previewRows.length}>Cetak Form</Button><Button onClick={() => setPreviewPo('')}>Tutup</Button></Space>}>
      {previewLoading ? <Card loading /> : <div style={{ background: '#fff', color: '#111', padding: 16, overflowX: 'auto' }}>
        <div style={{ position: 'relative', minHeight: 88, textAlign: 'center', paddingTop: 8 }}>
          <img src="/aqpa-report-logo.jpeg" alt="AQPA Indonesia" style={{ position: 'absolute', top: 0, left: 0, width: 135, height: 'auto' }} />
          <Text strong style={{ fontSize: 18 }}>REPORT QC - {previewType.toUpperCase()} - GRP</Text>
        </div>
        <Row gutter={[24, 4]} style={{ margin: '0 0 16px' }}>
          <Col span={12}><div>Inspection Doc No.　:　{previewType === 'incoming' ? previewPo : '0'}</div><div>Inspection Date　　:　{reportDateLabel}</div><div>PIC　　　　　　　 :　{reportPics || '-'}</div></Col>
          <Col span={12}><div>QC Report No　:　{qcReportNo}</div><div>Reference　　　:　{previewType === 'incoming' ? previewPo : '0'}</div><div>Vendor　　　　 :　{previewRows[0]?.vendor || '-'}</div></Col>
        </Row>
        <table style={{ width: '100%', minWidth: 1120, borderCollapse: 'collapse', fontSize: 11 }}>
          <thead>
            <tr style={{ background: '#e9eee1', textAlign: 'center' }}>
              <th rowSpan={2} style={previewTh}>Item</th><th rowSpan={2} style={previewTh}>Kode Barang</th><th rowSpan={2} style={previewTh}>Deskripsi Produk</th><th rowSpan={2} style={previewTh}>Qty</th><th rowSpan={2} style={previewTh}>Qty Cek</th><th colSpan={2} style={previewTh}>QC Result</th><th colSpan={2} style={previewTh}>% Result</th><th colSpan={4} style={previewTh}>NG Category</th><th rowSpan={2} style={previewTh}>QC Method</th><th rowSpan={2} style={previewTh}>Catatan</th>
            </tr>
            <tr style={{ background: '#e9eee1', textAlign: 'center' }}>{['OK', 'NG', 'OK', 'NG', 'Material', 'Dimensional', 'Visual', 'Marking'].map(label => <th key={label} style={previewTh}>{label}</th>)}</tr>
          </thead>
          <tbody>
            {previewRows.map((record, index) => <tr key={record.id}>
              {[index + 1, record.no_barang || '-', record.deskripsi_barang || '-', formatNumber(record.qty), record.qty_cek === '' || record.qty_cek == null ? '-' : formatNumber(record.qty_cek), record.hasil_ok === '' || record.hasil_ok == null ? '-' : formatNumber(record.hasil_ok), record.hasil_ng === '' || record.hasil_ng == null ? '-' : formatNumber(record.hasil_ng), record.ok_pct === '' || record.ok_pct == null ? '-' : `${formatNumber(record.ok_pct)}%`, record.ng_pct === '' || record.ng_pct == null ? '-' : `${formatNumber(record.ng_pct)}%`, record.ng_material || '-', record.ng_dimensional || '-', record.ng_visual || '-', record.ng_marking || '-', record.qc_method || '-', record.catatan || '-'].map((value, cellIndex) => <td key={cellIndex} style={{ ...previewTd, textAlign: cellIndex === 2 || cellIndex === 14 ? 'left' : 'center' }}>{value}</td>)}
            </tr>)}
            <tr style={{ background: '#e9eee1', fontWeight: 700 }}>
              {['TOTAL', '', '', formatNumber(previewTotals.qty), formatNumber(previewTotals.qty_cek), formatNumber(previewTotals.hasil_ok), formatNumber(previewTotals.hasil_ng), `${formatNumber(previewTotals.qty_cek ? previewTotals.hasil_ok / previewTotals.qty_cek * 100 : 0)}%`, `${formatNumber(previewTotals.qty_cek ? previewTotals.hasil_ng / previewTotals.qty_cek * 100 : 0)}%`, formatNumber(previewTotals.ng_material), formatNumber(previewTotals.ng_dimensional), formatNumber(previewTotals.ng_visual), formatNumber(previewTotals.ng_marking), '', ''].map((value, index) => <td key={index} style={previewTd}>{value}</td>)}
            </tr>
          </tbody>
        </table>
        <Row gutter={36} style={{ marginTop: 20 }}>
          <Col span={12}><div style={{ minHeight: 125, border: '1px solid #444', padding: 8 }}>Note :<br />{previewRows[0]?.note_admin || previewRows[0]?.catatan || 'Metode pengambilan sampling berdasarkan SOP QC Outgoing (QAC/G03)'}</div></Col>
          <Col span={12}><div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)' }}>{[['Inspected by', 'QC Inspector', reportPics || ''], ['Prepared by', 'QC Admin', ''], ['Reviewed by', 'QC Leader/Supervisor', '']].map(([title, role, name]) => <div key={title} style={{ border: '1px solid #444', marginLeft: -1, textAlign: 'center' }}><strong style={{ display: 'block', borderBottom: '1px solid #444' }}>{title}<br />{role}</strong><div style={{ height: 58 }} /><div style={{ textAlign: 'left', padding: 4 }}>Name : {name}<br />Date : {signatureDateLabel}</div></div>)}</div></Col>
        </Row>
        <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 16, fontSize: 10 }}><span>FO-QAC-SWG-01 Rev.1<br />Berlaku Mulai: 03-Feb-2026</span><span>Halaman : 1/1</span></div>
      </div>}
    </Modal>

    <Modal title={editingRow ? `Input Inspeksi AQPA — ${editingRow.no_po} / ${editingRow.no_barang}` : 'Input Inspeksi AQPA'} open={Boolean(editingRow)} onCancel={() => { if (!savingInspection) setEditingRow(null) }} onOk={saveInspection} confirmLoading={savingInspection} okText="Simpan Inspeksi" cancelText="Batal" width={1100} destroyOnClose>
      {editingRow && <><Card size="small" style={{ marginBottom: 16, background: '#f7f9fc' }}><Space wrap><Text strong>{editingRow.no_po}</Text><Text>{editingRow.no_barang}</Text><Text>{editingRow.deskripsi_barang}</Text><Text>{formatNumber(editingRow.qty)} {editingRow.uom}</Text></Space></Card><Form layout="vertical"><Row gutter={[16, 0]}>{INSPECTION_FIELDS.map(field => <Col xs={24} sm={12} lg={field.type === 'textarea' ? 24 : 8} key={field.key}><Form.Item label={field.label}>{renderInspectionField(field)}</Form.Item></Col>)}</Row></Form></>}
    </Modal>

    <Modal title={concessionRow ? `Form Konsesi — ${concessionRow.no_po} / ${concessionRow.no_barang}` : 'Form Konsesi'} open={Boolean(concessionRow)} onCancel={() => { if (!savingConcession) setConcessionRow(null) }} onOk={saveConcession} confirmLoading={savingConcession} okText="Simpan Konsesi" cancelText="Batal" width={760} destroyOnClose>
      {concessionRow && <><Card size="small" style={{ marginBottom: 16, background: '#f7f9fc' }}><Space wrap><Text strong>{concessionRow.no_po}</Text><Text>{concessionRow.no_barang}</Text><Text>{concessionRow.deskripsi_barang}</Text><Text>{formatNumber(concessionRow.qty)} {concessionRow.uom}</Text></Space></Card><Form layout="vertical"><Row gutter={[16, 0]}>{KONSESI_FORM_FIELDS.map(field => <Col xs={24} sm={12} key={field.key}><Form.Item label={field.label}>{renderConcessionField(field)}</Form.Item></Col>)}</Row></Form></>}
    </Modal>

    <Modal title={hydrotestRow ? `Form Hydrotest — ${hydrotestRow.no_po} / ${hydrotestRow.no_barang}` : 'Form Hydrotest'} open={Boolean(hydrotestRow)} onCancel={() => { if (!savingHydrotest) setHydrotestRow(null) }} onOk={saveHydrotest} confirmLoading={savingHydrotest} okText="Simpan Hydrotest" cancelText="Batal" width={1000} destroyOnClose>
      {hydrotestRow && <><Card size="small" style={{ marginBottom: 16, background: '#f7f9fc' }}><Space wrap><Text strong>{hydrotestRow.no_po}</Text><Text>{hydrotestRow.no_barang}</Text><Text>{hydrotestRow.deskripsi_barang}</Text></Space></Card><Form layout="vertical"><Row gutter={[16, 0]}>{HYDROTEST_FORM_FIELDS.map(field => <Col xs={24} sm={12} lg={8} key={field.key}><Form.Item label={field.key === 'qty_produk_hydrotest' ? 'Qty Pesanan' : field.label}>{renderHydrotestField(field)}</Form.Item></Col>)}</Row></Form></>}
    </Modal>
  </>
}
