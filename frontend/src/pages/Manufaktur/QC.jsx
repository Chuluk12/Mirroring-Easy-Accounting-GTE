import { useCallback, useEffect, useRef, useState } from 'react'
import {
  Button, Card, Col, DatePicker, Empty, Form, Input, InputNumber, message, Modal, Pagination, Statistic,
  Row, Select, Space, Table, Tag, Tooltip, Typography,
} from 'antd'
import {
  AuditOutlined, DownloadOutlined, EditOutlined, ExperimentOutlined, ReloadOutlined, SearchOutlined,
} from '@ant-design/icons'
import dayjs from 'dayjs'
import api from '../../api/client'
import { exportRowsToXLS } from '../../utils/exportXls'

const { RangePicker } = DatePicker
const { Search } = Input
const { Text } = Typography
const DEFAULT_PAGE_SIZE = 20
const getCurrentMonthRange = () => [dayjs().startOf('month'), dayjs().endOf('month')]
const INSPECTOR_OPTIONS = ['Ariswandi', 'Fadil', 'Hasan', 'Iqbal', 'David', 'Roni', 'Nazril', 'Totok', 'Sumadi']
const ASSESSMENT_OPTIONS = ['Fajar', 'Nurhaq', 'Tutur']
const DEPARTMENT_OPTIONS = [
  'Braiding', 'Braiding & Gasketing', 'Fabrication', 'Gasketing',
  'Gasketing & Fabrication', 'Gasketing & Machining', 'Gasketing & Rubber',
  'Insulation', 'Insulation & Fabrication', 'Machining', 'Machining & Fabrication',
  'Metal Bellows', 'Metal Bellows & Fabrication', 'Rubber',
  'Rubber & Fabrication', 'Rubber & Machining', 'SWG',
]
const PRODUCT_CATEGORY_OPTIONS = [
  'Fabric Expansion Joint', 'Metallic Expansion Joint', 'Rubber Expansion Joint',
  'Gland Packing', 'Removable Thermal Insulation', 'Graphite Molded',
  'Gland Packing Molded', 'Metallic Flexible Joint', 'Rubber Flexible Joint',
  'Spiral Wound Gasket', 'Telescopic', 'O-Ring', 'Miscellanous Metal Products',
  'Miscellanous Rubber Products', 'Miscellanous Fabric Products',
  'Miscellanous Polymers Products', 'Nonmetallic Gaskets', 'Metallic Gaskets',
  'Grooved Metal Gasket', 'Others',
]

const MANUAL_FIELDS = [
  { key: 'tahun', label: 'Tahun', type: 'number' },
  { key: 'bulan', label: 'Bulan', type: 'text' },
  { key: 'tanggal', label: 'Tanggal', type: 'number' },
  { key: 'eksternal_internal', label: 'Eksternal / Internal', type: 'text', calculated: true },
  { key: 'category_product', label: 'Kategori Produk', type: 'select', options: PRODUCT_CATEGORY_OPTIONS },
  {
    key: 'department',
    label: 'Department',
    type: 'select',
    options: DEPARTMENT_OPTIONS,
  },
  { key: 'qty_produksi', label: 'Qty Produksi', type: 'number' },
  { key: 'qty_cek', label: 'Qty Cek', type: 'number' },
  { key: 'hasil_ok', label: 'Hasil OK', type: 'number' },
  { key: 'hasil_ng', label: 'Hasil NG', type: 'number' },
  { key: 'ok_pct', label: 'OK (%)', type: 'percent', calculated: true },
  { key: 'ng_pct', label: 'NG (%)', type: 'percent', calculated: true },
  { key: 'non_cek_pct', label: 'Non Cek (%)', type: 'percent', calculated: true },
  { key: 'ng_visual', label: 'NG Visual', type: 'number' },
  { key: 'ng_dimensional', label: 'NG Dimensional', type: 'number' },
  { key: 'ng_material', label: 'NG Material', type: 'number' },
  { key: 'ng_marking', label: 'NG Marking', type: 'number' },
  {
    key: 'checked_by',
    label: 'Checked By.',
    type: 'select',
    options: INSPECTOR_OPTIONS,
  },
  { key: 'assessment_by', label: 'Assessment By.', type: 'select', options: ASSESSMENT_OPTIONS },
  { key: 'dept_assessment', label: 'Dept. Assessment', type: 'text' },
  { key: 'ng_assessment_pct', label: '% NG Assessment', type: 'percent', calculated: true },
  { key: 'qty_prod_vs_order_status', label: 'Qty Prod Vs Qty Order Status', type: 'text', calculated: true },
  { key: 'qty_prod_vs_check_status', label: 'Qty Prod Vs Qty Check Status', type: 'text', calculated: true },
  { key: 'qc_status', label: 'QC Status', type: 'text', calculated: true },
  { key: 'note_admin', label: 'Note Admin', type: 'textarea' },
  { key: 'catatan', label: 'Catatan', type: 'textarea' },
]
const KONSESI_FIELDS = [
  { key: 'no_fpk', label: 'No FPK', type: 'text' },
  { key: 'tgl_fpk', label: 'Tgl FPK', type: 'date' },
  { key: 'catatan_qc', label: 'Catatan QC', type: 'textarea' },
  { key: 'catatan_approval', label: 'Catatan Approval', type: 'textarea' },
  { key: 'made_by', label: 'Made by', type: 'text' },
  { key: 'approved_by', label: 'Approved By', type: 'text' },
  { key: 'dept_approved', label: 'Dept. Approved', type: 'text' },
]
const KONSESI_FORM_FIELDS = [
  ...KONSESI_FIELDS.slice(0, 2),
  { key: 'hasil_ng', label: 'Hasil NG', type: 'readonly-number' },
  ...KONSESI_FIELDS.slice(2),
]
const HYDROTEST_FIELDS = [
  { key: 'kategori_produk_hydrotest', label: 'Kategori Produk Hydrotest', type: 'text' },
  { key: 'bentuk_barang_hydrotest', label: 'Bentuk Barang Hydrotest', type: 'text' },
  { key: 'design_pressure', label: 'Design Pressure', type: 'number' },
  { key: 'hydro_test_bar', label: 'Hydro Test (Bar)', type: 'number' },
  { key: 'pneumatic_test_report_bar', label: 'Pneumatic Test Report (Bar)', type: 'number' },
  { key: 'qty_cek2', label: 'QTY CEK2', type: 'number' },
  { key: 'qty_ok_hydrotest', label: 'QTY OK', type: 'number' },
  { key: 'qty_ng_hydrotest', label: 'QTY NG', type: 'number' },
  { key: 'qty_repair_reproduksi', label: 'QTY Repair / Reproduksi', type: 'number' },
  { key: 'total_qty_setelah_repair_reproduksi', label: 'Total QTY Setelah Repair/Reproduksi', type: 'number' },
  { key: 'tested_by2', label: 'Tested By.2', type: 'select', options: INSPECTOR_OPTIONS },
  { key: 'assessment_by83', label: 'Assessment By.83', type: 'select', options: ASSESSMENT_OPTIONS },
  { key: 'dept_assessment94', label: 'Dept. Assessment94', type: 'select', options: DEPARTMENT_OPTIONS },
]
const HYDROTEST_FORM_FIELDS = [
  { key: 'qty_produk_hydrotest', label: 'QTY Produk', type: 'readonly-number' },
  { key: 'uom_hydrotest', label: 'UOM', type: 'readonly-text' },
  ...HYDROTEST_FIELDS,
]

const QC_MONTHS = [
  'Januari', 'Februari', 'Maret', 'April', 'Mei', 'Juni',
  'Juli', 'Agustus', 'September', 'Oktober', 'November', 'Desember',
]
const EDIT_FIELDS = [
  { key: 'tanggal_qc', label: 'Tahun / Bulan / Tanggal', type: 'ymd' },
  ...MANUAL_FIELDS.filter(field => !['tahun', 'bulan', 'tanggal'].includes(field.key)),
]

const getMonthNumber = value => {
  const numeric = Number(value)
  if (numeric >= 1 && numeric <= 12) return numeric
  const normalized = String(value || '').trim().toLocaleLowerCase('id-ID')
  const index = QC_MONTHS.findIndex(month => month.toLocaleLowerCase('id-ID') === normalized)
  return index >= 0 ? index + 1 : null
}

const STATUS_COLORS = {
  'Belum dimulai': 'default',
  Diproses: 'processing',
  Selesai: 'success',
}

const CORE_COLUMNS = [
  { key: 'no_spk', label: 'No SPK', type: 'text', width: 165 },
  { key: 'tanggal_spk', label: 'Tgl. SPK', type: 'date', width: 110 },
  { key: 'tgl_diharapkan', label: 'Tgl. Diharapkan', type: 'date', width: 125 },
  { key: 'no_po', label: 'No. PO', type: 'text', width: 145 },
  { key: 'no_so', label: 'No. SO', type: 'text', width: 145 },
  { key: 'tgl_so', label: 'Tgl SO', type: 'date', width: 110 },
  { key: 'category_product', label: 'Kategori Produk', type: 'text', width: 190 },
  { key: 'no_barang', label: 'No Barang', type: 'text', width: 180 },
  { key: 'deskripsi_barang', label: 'Deskripsi Barang', type: 'text', width: 290 },
  { key: 'keterangan', label: 'Keterangan', type: 'text', width: 220 },
  { key: 'qty_barang', label: 'Qty Barang', type: 'number', width: 105 },
  { key: 'uom', label: 'Uom', type: 'text', width: 75 },
  { key: 'status_spk', label: 'Status SPK', type: 'status', width: 120 },
]

const MANUAL_EXPORT_COLUMNS = MANUAL_FIELDS.map(field => ({
  key: field.key,
  label: field.label,
  type: ['date', 'number', 'percent'].includes(field.type) ? field.type : undefined,
})).filter(field => field.key !== 'category_product')
const KONSESI_EXPORT_COLUMNS = KONSESI_FIELDS.map(field => ({
  key: field.key,
  label: field.label,
  type: field.type === 'date' ? 'date' : undefined,
}))
const HYDROTEST_EXPORT_COLUMNS = [
  { key: 'qty_produk_hydrotest', label: 'QTY Produk', type: 'number' },
  { key: 'uom_hydrotest', label: 'UOM' },
  ...HYDROTEST_FIELDS.map(field => ({
    key: field.key,
    label: field.label,
    type: field.type === 'number' ? 'number' : undefined,
  })),
]

const formatDate = value => value ? dayjs(value).format('DD/MM/YYYY') : '-'
const formatNumber = value => value === null || value === undefined || value === ''
  ? '-'
  : Number(value).toLocaleString('id-ID', { maximumFractionDigits: 2 })

const applyQCFormulas = record => {
  const qtyCek = Number(record.qty_cek) || 0
  const hasilOK = Number(record.hasil_ok) || 0
  const hasilNG = Number(record.hasil_ng) || 0
  const percentage = value => qtyCek ? (value / qtyCek) * 100 : 0
  return {
    ...record,
    qty_produk_hydrotest: record.qty_barang,
    uom_hydrotest: record.uom,
    eksternal_internal: String(record.no_po || '').trim() ? 'External' : 'Internal',
    ok_pct: percentage(hasilOK),
    ng_pct: percentage(hasilNG),
    // Sesuai formula Excel yang diberikan: Non Cek memakai Hasil NG.
    non_cek_pct: percentage(hasilNG),
    qc_status: hasilOK === qtyCek && hasilOK !== 0
      ? '100% Good'
      : hasilNG === qtyCek && hasilNG !== 0
        ? 'NG 100%'
        : 'NG Partial',
    qty_prod_vs_order_status: Number(record.qty_barang) === (Number(record.qty_produksi) || 0)
      || Number(record.qty_barang) < (Number(record.qty_produksi) || 0)
      ? 'Complete'
      : Number(record.qty_barang) > (Number(record.qty_produksi) || 0) && (Number(record.qty_produksi) || 0) > 0
        ? 'Selesai Sebagian'
        : (Number(record.qty_produksi) || 0) === 0
          ? 'Belum di produksi'
          : '',
    qty_prod_vs_check_status: (Number(record.qty_produksi) || 0) > qtyCek && qtyCek !== 0
      ? 'Sdh di Check Sebagian'
      : (Number(record.qty_produksi) || 0) === qtyCek && (Number(record.qty_produksi) || 0) !== 0
        ? 'All Checked'
        : 'Blm ada product',
    ng_assessment_pct: record.hasil_ng !== null && record.hasil_ng !== undefined && record.hasil_ng !== ''
      && String(record.dept_assessment || '').trim().toUpperCase() !== 'QC' ? 100 : 0,
  }
}

export default function QC() {
  const [data, setData] = useState([])
  const [summary, setSummary] = useState(null)
  const [summaryLoading, setSummaryLoading] = useState(false)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [search, setSearch] = useState('')
  const [dateRange, setDateRange] = useState(getCurrentMonthRange)
  const [pagination, setPagination] = useState({ current: 1, pageSize: DEFAULT_PAGE_SIZE, total: 0 })
  const [editingRow, setEditingRow] = useState(null)
  const [manualDraft, setManualDraft] = useState({})
  const [konsesiRow, setKonsesiRow] = useState(null)
  const [konsesiDraft, setKonsesiDraft] = useState({})
  const [savingKonsesi, setSavingKonsesi] = useState(false)
  const [hydrotestRow, setHydrotestRow] = useState(null)
  const [hydrotestDraft, setHydrotestDraft] = useState({})
  const [savingHydrotest, setSavingHydrotest] = useState(false)
  const searchRef = useRef('')
  const dateRangeRef = useRef(getCurrentMonthRange())

  const fetchData = useCallback(async (
    page = 1,
    pageSize = DEFAULT_PAGE_SIZE,
    searchValue = searchRef.current,
    dates = dateRangeRef.current,
  ) => {
    setLoading(true)
    try {
      const params = { offset: (page - 1) * pageSize, limit: pageSize }
      if (searchValue) params.search = searchValue
      if (dates?.[0]) params.date_from = dates[0].format('YYYY-MM-DD')
      if (dates?.[1]) params.date_to = dates[1].format('YYYY-MM-DD')
      const response = await api.get('/api/qc', { params })
      const rows = (response.data.data || []).map(applyQCFormulas)
      setData(rows)
      setPagination({ current: page, pageSize, total: Number(response.data.total || 0) })
    } catch (error) {
      message.error(error.response?.data?.message || 'Gagal memuat Inpeksi SPK')
    } finally {
      setLoading(false)
    }
  }, [])

  const fetchSummary = useCallback(async () => {
    setSummaryLoading(true)
    try {
      const params = {}
      if (searchRef.current) params.search = searchRef.current
      if (dateRangeRef.current?.[0]) params.date_from = dateRangeRef.current[0].format('YYYY-MM-DD')
      if (dateRangeRef.current?.[1]) params.date_to = dateRangeRef.current[1].format('YYYY-MM-DD')
      const response = await api.get('/api/qc/summary', { params })
      setSummary(response.data)
    } catch (error) {
      setSummary(null)
      message.error(error.response?.data?.message || 'Gagal memuat ringkasan Inspeksi SPK')
    } finally {
      setSummaryLoading(false)
    }
  }, [])

  useEffect(() => {
    fetchData()
    fetchSummary()
  }, [fetchData, fetchSummary])

  const applySearch = value => {
    searchRef.current = value.trim()
    setSearch(value)
    fetchData(1, pagination.pageSize, searchRef.current, dateRangeRef.current)
    fetchSummary()
  }

  const handleDateChange = dates => {
    const next = dates || [null, null]
    dateRangeRef.current = next
    setDateRange(next)
    fetchData(1, pagination.pageSize, searchRef.current, next)
    fetchSummary()
  }

  const handleReset = () => {
    const currentMonth = getCurrentMonthRange()
    searchRef.current = ''
    dateRangeRef.current = currentMonth
    setSearch('')
    setDateRange(currentMonth)
    fetchData(1, pagination.pageSize, '', currentMonth)
    fetchSummary()
  }

  const openEditor = record => {
    setEditingRow(record)
    const draft = Object.fromEntries(EDIT_FIELDS.map(field => [field.key, record[field.key] ?? '']))
    draft.eksternal_internal = String(record.no_po || '').trim() ? 'External' : 'Internal'
    draft.dept_assessment = String(draft.dept_assessment || '').trim() || 'QC'
    const month = getMonthNumber(record.bulan)
    if (record.tahun && month && record.tanggal) {
      draft.tanggal_qc = `${record.tahun}-${String(month).padStart(2, '0')}-${String(record.tanggal).padStart(2, '0')}`
    }
    setManualDraft(draft)
  }

  const closeEditor = () => {
    if (saving) return
    setEditingRow(null)
    setManualDraft({})
  }

  const openKonsesiForm = record => {
    setKonsesiRow(record)
    setKonsesiDraft(Object.fromEntries(KONSESI_FIELDS.map(field => [field.key, record[field.key] || ''])))
  }

  const saveKonsesi = async () => {
    if (!konsesiRow) return
    setSavingKonsesi(true)
    try {
      const payload = Object.fromEntries(KONSESI_FIELDS.map(field => [field.key, konsesiDraft[field.key] || '']))
      await api.put(`/api/qc/${konsesiRow.wodet_id}`, payload)
      message.success('Data Form Konsesi berhasil disimpan')
      setKonsesiRow(null)
      setKonsesiDraft({})
      fetchData(pagination.current, pagination.pageSize)
    } catch (error) {
      message.error(error.response?.data?.message || 'Gagal menyimpan Form Konsesi')
    } finally {
      setSavingKonsesi(false)
    }
  }

  const openHydrotestForm = record => {
    setHydrotestRow(record)
    setHydrotestDraft(Object.fromEntries(HYDROTEST_FIELDS.map(field => [field.key, record[field.key] ?? ''])))
  }

  const saveHydrotest = async () => {
    if (!hydrotestRow) return
    setSavingHydrotest(true)
    try {
      const payload = Object.fromEntries(HYDROTEST_FIELDS.map(field => [field.key, hydrotestDraft[field.key] ?? '']))
      await api.put(`/api/qc/${hydrotestRow.wodet_id}`, payload)
      message.success('Data Form Hydrotest berhasil disimpan')
      setHydrotestRow(null)
      setHydrotestDraft({})
      fetchData(pagination.current, pagination.pageSize)
    } catch (error) {
      message.error(error.response?.data?.message || 'Gagal menyimpan Form Hydrotest')
    } finally {
      setSavingHydrotest(false)
    }
  }

  const saveManualData = async () => {
    if (!editingRow) return
    const qtyCek = Number(manualDraft.qty_cek) || 0
    const hasilOK = Number(manualDraft.hasil_ok) || 0
    const hasilNG = Number(manualDraft.hasil_ng) || 0
    if (hasilOK + hasilNG > qtyCek) {
      message.error('Jumlah Hasil OK dan Hasil NG tidak boleh melebihi Qty Cek')
      return
    }
    setSaving(true)
    try {
    const payload = applyQCFormulas({ ...manualDraft, no_po: editingRow.no_po, qty_barang: editingRow.qty_barang })
      payload.dept_assessment = String(payload.dept_assessment || '').trim() || 'QC'
      const selectedDate = payload.tanggal_qc ? dayjs(payload.tanggal_qc) : null
      delete payload.tanggal_qc
      payload.tahun = selectedDate?.isValid() ? selectedDate.year() : ''
      payload.bulan = selectedDate?.isValid() ? QC_MONTHS[selectedDate.month()] : ''
      payload.tanggal = selectedDate?.isValid() ? selectedDate.date() : ''
      await api.put(`/api/qc/${editingRow.wodet_id}`, payload)
      message.success('Data Inpeksi SPK berhasil disimpan')
      setEditingRow(null)
      setManualDraft({})
      fetchData(pagination.current, pagination.pageSize)
      fetchSummary()
    } catch (error) {
      message.error(error.response?.data?.message || 'Gagal menyimpan data Inpeksi SPK')
    } finally {
      setSaving(false)
    }
  }

  const fetchAllRowsForExport = async () => {
    const rows = []
    let offset = 0
    const limit = 100
    let hasMore = true
    while (hasMore) {
      const params = { offset, limit }
      if (searchRef.current) params.search = searchRef.current
      if (dateRangeRef.current?.[0]) params.date_from = dateRangeRef.current[0].format('YYYY-MM-DD')
      if (dateRangeRef.current?.[1]) params.date_to = dateRangeRef.current[1].format('YYYY-MM-DD')
      const response = await api.get('/api/qc', { params })
      const batch = response.data.data || []
      rows.push(...batch.map(applyQCFormulas))
      offset += batch.length
      hasMore = batch.length === limit
    }
    return rows
  }

  const handleExport = () => exportRowsToXLS({
    fetchRows: fetchAllRowsForExport,
    columns: [
      ...CORE_COLUMNS.map(column => ({ key: column.key, label: column.label, type: column.type === 'status' ? undefined : column.type })),
      ...MANUAL_EXPORT_COLUMNS,
      ...KONSESI_EXPORT_COLUMNS,
      ...HYDROTEST_EXPORT_COLUMNS,
    ],
    filename: 'Inpeksi_SPK',
    sheetName: 'Inpeksi SPK',
    message,
    setExporting,
    loadingText: 'Mengambil seluruh data Inpeksi SPK...',
    auditModule: 'qc',
    auditDescription: 'Export Inpeksi SPK',
    useWorkbook: true,
  })

  const columns = [
    ...CORE_COLUMNS.map(column => ({
      title: column.label,
      dataIndex: column.key,
      key: column.key,
      width: column.width,
      fixed: column.key === 'no_spk' ? 'left' : undefined,
      sorter: ['no_spk', 'no_barang', 'qty_barang', 'tanggal_spk'].includes(column.key)
        ? (a, b) => String(a[column.key] ?? '').localeCompare(String(b[column.key] ?? ''), 'id', { numeric: true })
        : undefined,
      render: value => {
        if (column.type === 'date') return formatDate(value)
        if (column.type === 'number') return formatNumber(value)
        if (column.type === 'status') {
          const status = value || 'Belum dimulai'
          return <Tag color={STATUS_COLORS[status] || 'default'}>{status}</Tag>
        }
        return value || '-'
      },
    })),
    ...[...MANUAL_FIELDS.filter(field => field.key !== 'category_product'), ...KONSESI_FIELDS, ...HYDROTEST_EXPORT_COLUMNS].map(field => ({
      title: field.label,
      dataIndex: field.key,
      key: field.key,
      width: field.type === 'textarea' ? 180 : 135,
      onCell: () => ({ style: { background: '#effaf0' } }),
      render: value => {
        if (value === null || value === undefined || value === '') return <Text type="secondary">-</Text>
        if (field.type === 'date') return formatDate(value)
        if (field.type === 'number') return formatNumber(value)
        if (field.type === 'percent') return `${formatNumber(value)}%`
        return <Tooltip title={String(value)}><span>{String(value)}</span></Tooltip>
      },
    })),
    {
      title: 'Aksi',
      key: 'action',
      width: 330,
      fixed: 'right',
      render: (_, record) => (
        <Space size={4} wrap={false}>
          <Button
            size="small"
            type="primary"
            icon={<EditOutlined />}
            onClick={() => openEditor(record)}
            title="Isi atau ubah data inspeksi"
          >
            Inspeksi
          </Button>
          <Button
            size="small"
            icon={<AuditOutlined />}
            onClick={() => openKonsesiForm(record)}
            title="Isi atau ubah data konsesi"
          >
            Konsesi
          </Button>
          <Button
            size="small"
            icon={<ExperimentOutlined />}
            onClick={() => openHydrotestForm(record)}
            title="Isi atau ubah data hydrotest"
          >
            Hydrotest
          </Button>
        </Space>
      ),
    },
  ]

  const renderManualInput = field => {
    const value = field.calculated
      ? applyQCFormulas({ ...manualDraft, no_po: editingRow?.no_po, qty_barang: editingRow?.qty_barang })[field.key]
      : manualDraft[field.key]
    if (field.type === 'number') {
      const isResultCount = field.key === 'hasil_ok' || field.key === 'hasil_ng'
      const qtyCek = Number(manualDraft.qty_cek) || 0
      const otherResult = Number(manualDraft[field.key === 'hasil_ok' ? 'hasil_ng' : 'hasil_ok']) || 0
      const resultMax = isResultCount ? Math.max(0, qtyCek - otherResult) : undefined
      return <InputNumber style={{ width: '100%' }} min={0} max={resultMax} disabled={field.calculated} value={value === '' ? null : value} onChange={next => setManualDraft(draft => ({ ...draft, [field.key]: next ?? '' }))} />
    }
    if (field.type === 'percent') return <InputNumber style={{ width: '100%' }} disabled value={value} formatter={number => `${number}%`} />
    if (field.type === 'date' || field.type === 'ymd') {
      return <DatePicker style={{ width: '100%' }} format="DD/MM/YYYY" value={value ? dayjs(value) : null} onChange={next => setManualDraft(draft => ({ ...draft, [field.key]: next ? next.format('YYYY-MM-DD') : '' }))} />
    }
    if (field.type === 'select') {
      return <Select allowClear value={value || undefined} options={field.options.map(option => ({ value: option, label: option }))} onChange={next => setManualDraft(draft => ({ ...draft, [field.key]: next || '' }))} />
    }
    if (field.type === 'textarea') {
      return <Input.TextArea rows={3} value={value} onChange={event => setManualDraft(draft => ({ ...draft, [field.key]: event.target.value }))} />
    }
    return <Input disabled={field.calculated} value={value} onChange={event => setManualDraft(draft => ({ ...draft, [field.key]: event.target.value }))} />
  }

  return (
    <div style={{ maxWidth: 1600 }}>
      <Card
        title={<span><AuditOutlined style={{ marginRight: 8, color: '#1a73e8' }} />Inpeksi SPK</span>}
        extra={(
          <Space wrap className="qc-filter-toolbar">
            <RangePicker value={dateRange} onChange={handleDateChange} format="DD/MM/YYYY" allowClear />
            <Search
              className="qc-search-control"
              allowClear
              value={search}
              placeholder="Cari SPK / SO / barang"
              onChange={event => { setSearch(event.target.value); if (!event.target.value) applySearch('') }}
              onSearch={applySearch}
            />
            <Button icon={<ReloadOutlined />} onClick={handleReset}>Reset</Button>
            <Button type="primary" icon={<DownloadOutlined />} loading={exporting} onClick={handleExport}>Export XLS</Button>
          </Space>
        )}
      >
        <Card size="small" title="Ringkasan Inspeksi SPK" loading={summaryLoading} style={{ marginTop: 16 }}>
          <Row gutter={[12, 12]}>
            {[
              { title: 'Qty Cek', value: summary?.totals?.qty_cek },
              { title: 'Qty OK', value: summary?.totals?.qty_ok },
              { title: 'Qty NG', value: summary?.totals?.qty_ng },
              { title: 'NG Ratio', value: summary?.ng_ratio_pct, suffix: '%' },
            ].map(item => (
              <Col xs={12} sm={12} md={6} key={item.title}>
                <Card size="small" bordered>
                  <Statistic title={item.title} value={item.value || 0} precision={2} suffix={item.suffix} />
                </Card>
              </Col>
            ))}
          </Row>
          <div style={{ marginTop: 20, marginBottom: 8, fontWeight: 600 }}>Rincian NG</div>
          <Row gutter={[12, 12]}>
            {[
              ['NG Visual', 'ng_visual', 'visual'],
              ['NG Dimensional', 'ng_dimensional', 'dimensional'],
              ['NG Material', 'ng_material', 'material'],
              ['NG Marking', 'ng_marking', 'marking'],
            ].map(([title, valueKey, ratioKey]) => (
              <Col xs={12} sm={12} md={6} key={valueKey}>
                <Card size="small" bordered>
                  <Statistic title={title} value={summary?.totals?.[valueKey] || 0} precision={2} />
                  <Text type="secondary">{summary?.ng_category_pct?.[ratioKey] || 0}% dari Qty NG</Text>
                </Card>
              </Col>
            ))}
          </Row>
          <div style={{ marginTop: 20, marginBottom: 8, fontWeight: 600 }}>Pengecekan vs Produksi</div>
          <Row gutter={[12, 12]}>
            {[
              { title: 'Item Cek / Item Produksi', group: summary?.items, unit: 'item' },
              { title: 'Qty Cek / Qty Produksi', group: summary?.quantities, unit: 'qty' },
              { title: 'SPK Cek / SPK Produksi', group: summary?.spks, unit: 'SPK' },
            ].map(({ title, group, unit }) => (
              <Col xs={24} md={8} key={title}>
                <Card size="small" bordered>
                  <Statistic title={title} value={group?.checked_pct || 0} precision={2} suffix="%" />
                  <Text type="secondary">
                    {formatNumber(group?.checked || 0)} {unit} dicek dari {formatNumber(group?.produced || 0)} {unit} diproduksi
                  </Text>
                </Card>
              </Col>
            ))}
          </Row>
        </Card>
        <Card size="small" title="Report Kapasitas Inspector" loading={summaryLoading} style={{ marginTop: 16 }}>
          <Row gutter={[16, 16]}>
            {[
              { title: 'Inspector vs SPK Cek', key: 'spk_cek', label: 'SPK Cek' },
              { title: 'Inspector vs Item Cek', key: 'item_cek', label: 'Item Cek' },
              { title: 'Inspector vs Qty Cek', key: 'qty_cek', label: 'Qty Cek' },
            ].map(report => (
              <Col xs={24} xl={8} key={report.key}>
                <Table
                  size="small"
                  title={() => report.title}
                  rowKey="inspector"
                  pagination={false}
                  dataSource={summary?.inspectors || []}
                  columns={[
                    { title: 'Inspector', dataIndex: 'inspector', key: 'inspector' },
                    {
                      title: report.label,
                      dataIndex: report.key,
                      key: report.key,
                      align: 'right',
                      render: value => formatNumber(value),
                    },
                  ]}
                  locale={{ emptyText: 'Belum ada data pemeriksaan' }}
                />
              </Col>
            ))}
          </Row>
        </Card>
        <div className="qc-desktop-table" style={{ marginTop: 16 }}>
          <Table
            rowKey="wodet_id"
            size="small"
            loading={loading}
            columns={columns}
            dataSource={data}
            scroll={{ x: 5900, y: 'calc(100vh - 345px)' }}
            pagination={{
              current: pagination.current,
              pageSize: pagination.pageSize,
              total: pagination.total,
              showSizeChanger: true,
              pageSizeOptions: [10, 20, 50, 100],
              showTotal: total => `${total.toLocaleString('id-ID')} baris Inpeksi SPK`,
              onChange: (page, pageSize) => fetchData(page, pageSize),
            }}
          />
        </div>
        <div className="qc-mobile-list" style={{ marginTop: 16 }}>
          {loading && data.length === 0 ? (
            <Card loading />
          ) : data.length === 0 ? (
            <Empty description="Tidak ada data Inpeksi SPK" />
          ) : (
            data.map(record => (
              <Card key={record.wodet_id} size="small" className="qc-mobile-spk-card">
                <div className="qc-mobile-spk-heading">
                  <div>
                    <Text strong>{record.no_spk}</Text>
                    <Text type="secondary" className="qc-mobile-spk-date">{formatDate(record.tanggal_spk)}</Text>
                  </div>
                  <Tag color={STATUS_COLORS[record.status_spk] || 'default'}>
                    {record.status_spk || 'Belum dimulai'}
                  </Tag>
                </div>
                <div className="qc-mobile-spk-details">
                  <div><Text type="secondary">No Barang</Text><Text>{record.no_barang || '-'}</Text></div>
                  <div><Text type="secondary">Qty</Text><Text>{formatNumber(record.qty_barang)} {record.uom}</Text></div>
                  <div><Text type="secondary">No. PO</Text><Text>{record.no_po || '-'}</Text></div>
                  <div><Text type="secondary">No. SO</Text><Text>{record.no_so || '-'}</Text></div>
                  <div className="qc-mobile-spk-full">
                    <Text type="secondary">Kategori Produk</Text>
                    <Text>{record.category_product || '-'}</Text>
                  </div>
                  <div className="qc-mobile-spk-full">
                    <Text type="secondary">Deskripsi</Text>
                    <Text>{record.deskripsi_barang || '-'}</Text>
                  </div>
                </div>
                <div className="qc-mobile-spk-actions">
                  <Button size="small" type="primary" icon={<EditOutlined />} onClick={() => openEditor(record)}>Inspeksi</Button>
                  <Button size="small" icon={<AuditOutlined />} onClick={() => openKonsesiForm(record)}>Konsesi</Button>
                  <Button size="small" icon={<ExperimentOutlined />} onClick={() => openHydrotestForm(record)}>Hydrotest</Button>
                </div>
              </Card>
            ))
          )}
          <Pagination
            size="small"
            current={pagination.current}
            pageSize={pagination.pageSize}
            total={pagination.total}
            showSizeChanger
            pageSizeOptions={[10, 20, 50, 100]}
            showTotal={total => `${total.toLocaleString('id-ID')} baris`}
            onChange={(page, pageSize) => fetchData(page, pageSize)}
          />
        </div>
      </Card>

      <Modal
        title={editingRow ? `Input Inpeksi SPK — ${editingRow.no_spk} / ${editingRow.no_barang}` : 'Input Inpeksi SPK'}
        open={Boolean(editingRow)}
        onCancel={closeEditor}
        onOk={saveManualData}
        confirmLoading={saving}
        okText="Simpan Inpeksi SPK"
        cancelText="Batal"
        width={1100}
        destroyOnClose
      >
        {editingRow && (
          <>
            <Card size="small" style={{ marginBottom: 16, background: '#f7f9fc' }}>
              <Space wrap>
                <Text strong>{editingRow.no_spk}</Text>
                <Text>{editingRow.no_barang}</Text>
                <Text>{editingRow.deskripsi_barang}</Text>
                <Text>{formatNumber(editingRow.qty_barang)} {editingRow.uom}</Text>
              </Space>
            </Card>
            <Form layout="vertical">
              <Row gutter={[16, 0]}>
                {EDIT_FIELDS.map(field => (
                  <Col xs={24} sm={12} lg={field.type === 'textarea' ? 24 : 8} key={field.key}>
                    <Form.Item label={field.label}>{renderManualInput(field)}</Form.Item>
                  </Col>
                ))}
              </Row>
            </Form>
          </>
        )}
      </Modal>

      <Modal
        title={konsesiRow ? `Form Konsesi — ${konsesiRow.no_spk} / ${konsesiRow.no_barang}` : 'Form Konsesi'}
        open={Boolean(konsesiRow)}
        onCancel={() => { if (!savingKonsesi) setKonsesiRow(null) }}
        onOk={saveKonsesi}
        confirmLoading={savingKonsesi}
        okText="Simpan Konsesi"
        cancelText="Batal"
        width={720}
        destroyOnClose
      >
        {konsesiRow && (
          <>
            <Card size="small" style={{ marginBottom: 16, background: '#f7f9fc' }}>
              <Space wrap>
                <Text strong>{konsesiRow.no_spk}</Text>
                <Text>{konsesiRow.no_barang}</Text>
                <Text>{konsesiRow.deskripsi_barang}</Text>
                <Text>{formatNumber(konsesiRow.qty_barang)} {konsesiRow.uom}</Text>
              </Space>
            </Card>
            <Form layout="vertical">
              <Row gutter={[16, 0]}>
                {KONSESI_FORM_FIELDS.map(field => (
                  <Col xs={24} sm={12} key={field.key}>
                    <Form.Item label={field.label}>
                      {field.type === 'readonly-number' ? (
                        <InputNumber style={{ width: '100%' }} value={konsesiRow.hasil_ng === '' || konsesiRow.hasil_ng == null ? null : Number(konsesiRow.hasil_ng)} disabled />
                      ) : field.type === 'date' ? (
                        <DatePicker
                          style={{ width: '100%' }}
                          format="DD/MM/YYYY"
                          value={konsesiDraft[field.key] ? dayjs(konsesiDraft[field.key]) : null}
                          onChange={next => setKonsesiDraft(draft => ({ ...draft, [field.key]: next ? next.format('YYYY-MM-DD') : '' }))}
                        />
                      ) : field.type === 'textarea' ? (
                        <Input.TextArea
                          rows={3}
                          value={konsesiDraft[field.key] || ''}
                          onChange={event => setKonsesiDraft(draft => ({ ...draft, [field.key]: event.target.value }))}
                        />
                      ) : (
                        <Input
                          value={konsesiDraft[field.key] || ''}
                          onChange={event => setKonsesiDraft(draft => ({ ...draft, [field.key]: event.target.value }))}
                        />
                      )}
                    </Form.Item>
                  </Col>
                ))}
              </Row>
            </Form>
          </>
        )}
      </Modal>

      <Modal
        title={hydrotestRow ? `Form Hydrotest — ${hydrotestRow.no_spk} / ${hydrotestRow.no_barang}` : 'Form Hydrotest'}
        open={Boolean(hydrotestRow)}
        onCancel={() => { if (!savingHydrotest) setHydrotestRow(null) }}
        onOk={saveHydrotest}
        confirmLoading={savingHydrotest}
        okText="Simpan Hydrotest"
        cancelText="Batal"
        width={1000}
        destroyOnClose
      >
        {hydrotestRow && (
          <>
            <Card size="small" style={{ marginBottom: 16, background: '#f7f9fc' }}>
              <Space wrap>
                <Text strong>{hydrotestRow.no_spk}</Text>
                <Text>{hydrotestRow.no_barang}</Text>
                <Text>{hydrotestRow.deskripsi_barang}</Text>
              </Space>
            </Card>
            <Form layout="vertical">
              <Row gutter={[16, 0]}>
                {HYDROTEST_FORM_FIELDS.map(field => (
                  <Col xs={24} sm={12} lg={8} key={field.key}>
                    <Form.Item label={field.label}>
                      {field.type === 'readonly-number' ? (
                        <InputNumber style={{ width: '100%' }} value={Number(hydrotestRow.qty_barang) || 0} disabled />
                      ) : field.type === 'readonly-text' ? (
                        <Input value={hydrotestRow.uom || ''} disabled />
                      ) : field.type === 'number' ? (
                        <InputNumber
                          style={{ width: '100%' }}
                          value={hydrotestDraft[field.key] === '' ? null : hydrotestDraft[field.key]}
                          onChange={value => setHydrotestDraft(draft => ({ ...draft, [field.key]: value ?? '' }))}
                        />
                      ) : field.type === 'select' ? (
                        <Select
                          allowClear
                          value={hydrotestDraft[field.key] || undefined}
                          options={field.options.map(option => ({ value: option, label: option }))}
                          onChange={value => setHydrotestDraft(draft => ({ ...draft, [field.key]: value || '' }))}
                        />
                      ) : (
                        <Input
                          value={hydrotestDraft[field.key] || ''}
                          onChange={event => setHydrotestDraft(draft => ({ ...draft, [field.key]: event.target.value }))}
                        />
                      )}
                    </Form.Item>
                  </Col>
                ))}
              </Row>
            </Form>
          </>
        )}
      </Modal>
    </div>
  )
}
