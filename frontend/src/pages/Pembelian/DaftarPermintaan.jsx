import { useEffect, useState, useCallback, useRef } from 'react'
import { Table, Input, Card, Badge, DatePicker, Select, Row, Col, Statistic, Space, Button, Tooltip, Typography, message } from 'antd'
import { FileExcelOutlined, SearchOutlined, ReloadOutlined, FileTextOutlined, ClockCircleOutlined, CheckCircleOutlined, ShoppingCartOutlined } from '@ant-design/icons'
import api from '../../api/client'
import { exportRowsToXLS } from '../../utils/exportXls'
import { withTableSorters } from '../../utils/tableSorters'
import { useAuth } from '../../context/AuthContext'
import { filterColumnsByPermission, filterExportColumnsByPermission } from '../../utils/columnPermissions'
import useVisiblePolling from '../../hooks/useVisiblePolling'
import dayjs from 'dayjs'

const { Search } = Input
const { RangePicker } = DatePicker
const { Text } = Typography
const getCurrentMonthRange = () => [dayjs().startOf('month'), dayjs().endOf('month')]
const MONTH_OPTIONS = [
  'Januari', 'Februari', 'Maret', 'April', 'Mei', 'Juni',
  'Juli', 'Agustus', 'September', 'Oktober', 'November', 'Desember',
].map((label, index) => ({ value: index + 1, label }))
const PERMINTAAN_EXPORT_COLS = [
  { key: 'no_barang', label: 'No Barang' },
  { key: 'deskripsi_barang', label: 'Deskripsi Barang' },
  { key: 'qty', label: 'Qty PR' },
  { key: 'unit', label: 'Uom PR' },
  { key: 'no_permintaan', label: 'No PR' },
  { key: 'tgl_permintaan', label: 'Tgl PR', type: 'date' },
  { key: 'deskripsi_pr', label: 'Deskripsi PR' },
  { key: 'status_pr', label: 'Status PR' },
  { key: 'qty_po', label: 'Qty PO' },
  { key: 'unit_po', label: 'Uom PO' },
  { key: 'no_po', label: 'No PO' },
  { key: 'tgl_po', label: 'Tgl PO', type: 'date' },
  { key: 'vendor', label: 'Vendor' },
  { key: 'harga_satuan', label: 'Harga Satuan', type: 'accounting' },
  { key: 'total_pesanan', label: 'Total Pesanan', type: 'accounting' },
  { key: 'status_po', label: 'Status PO' },
  { key: 'target_diterima', label: 'Target Diterima', type: 'date' },
  { key: 'tgl_diterima', label: 'Tgl Diterima', type: 'date' },
  { key: 'no_bpb', label: 'No BPB' },
  { key: 'negara_pemasok', label: 'Negara Pemasok' },
  { key: 'kurs', label: 'Kurs', type: 'number' },
  { key: 'akun_persediaan', label: 'Akun Persediaan' },
].map(column => ({ type: 'general', ...column }))

export default function DaftarPermintaan() {
  const { user } = useAuth()
  const [data, setData]         = useState([])
  const [loading, setLoading]   = useState(false)
  const [pagination, setPagination] = useState({ current: 1, pageSize: 20, total: 0 })
  const [stats, setStats]       = useState({ total: 0, menunggu: 0, dipesan: 0, diterima: 0 })
  const [dateRange, setDateRange] = useState(getCurrentMonthRange)
  const [exportYear, setExportYear] = useState(dayjs().year())
  const [exportMonth, setExportMonth] = useState(dayjs().month() + 1)
  const [statusFilter, setStatusFilter] = useState('')
  const [search, setSearch]     = useState('')
  const [exporting, setExporting] = useState(false)

  const searchRef    = useRef('')
  const pageRef      = useRef(1)
  const pageSizeRef  = useRef(20)
  const dateRangeRef = useRef(getCurrentMonthRange())
  const statusRef    = useRef('')

  const fetchData = useCallback(async (page, pageSize, searchVal, dates, statusVal, showLoading = true) => {
    if (showLoading) setLoading(true)
    try {
      const params = { offset: (page - 1) * pageSize, limit: pageSize }
      if (searchVal)  params.search  = searchVal
      if (statusVal)  params.status  = statusVal
      if (dates?.[0]) params.date_from = dates[0].format('YYYY-MM-DD')
      if (dates?.[1]) params.date_to   = dates[1].format('YYYY-MM-DD')

      const res = await api.get('/api/permintaan', { params })
      const rows = res.data.data || []
      setData(rows)
      setPagination(prev => ({ ...prev, current: page, pageSize, total: page * pageSize + (rows.length === pageSize ? pageSize : 0) }))

      // Stats — ambil semua tanpa filter status
      const summaryParams = {}
      if (searchVal)  summaryParams.search    = searchVal
      if (dates?.[0]) summaryParams.date_from = dates[0].format('YYYY-MM-DD')
      if (dates?.[1]) summaryParams.date_to   = dates[1].format('YYYY-MM-DD')
      const summaryRes = await api.get('/api/permintaan/summary', { params: summaryParams })
      const summary = summaryRes.data || {}
      setStats({
        total:    summary.total || 0,
        menunggu: summary.menunggu || 0,
        dipesan:  summary.dipesan || 0,
        diterima: summary.diterima || 0,
      })
    } catch (e) { console.error(e) }
    finally { if (showLoading) setLoading(false) }
  }, [])

  useEffect(() => {
    fetchData(1, 20, '', dateRangeRef.current, '')
  }, [fetchData])

  useVisiblePolling(() => {
    fetchData(pageRef.current, pageSizeRef.current, searchRef.current, dateRangeRef.current, statusRef.current, false)
  }, 30000)

  const handleSearch = val => {
    searchRef.current = val; setSearch(val); pageRef.current = 1
    fetchData(1, pageSizeRef.current, val, dateRangeRef.current, statusRef.current)
  }
  const handleDate = dates => {
    dateRangeRef.current = dates; setDateRange(dates || [null, null]); pageRef.current = 1
    fetchData(1, pageSizeRef.current, searchRef.current, dates, statusRef.current)
  }
  const handleStatus = val => {
    statusRef.current = val || ''; setStatusFilter(val || ''); pageRef.current = 1
    fetchData(1, pageSizeRef.current, searchRef.current, dateRangeRef.current, val || '')
  }
  const handleReset = () => {
    const currentMonth = getCurrentMonthRange()
    searchRef.current = ''; dateRangeRef.current = currentMonth; statusRef.current = ''
    setSearch(''); setDateRange(currentMonth); setStatusFilter('')
    fetchData(1, 20, '', currentMonth, '')
  }
  const runExport = ({ dates, searchVal = '', statusVal = '', filename }) => exportRowsToXLS({
    fetchRows: async () => {
      const params = {}
      if (searchVal) params.search = searchVal
      if (statusVal) params.status = statusVal
      if (dates?.[0]) params.date_from = dates[0].format('YYYY-MM-DD')
      if (dates?.[1]) params.date_to = dates[1].format('YYYY-MM-DD')
      const res = await api.get('/api/permintaan/export', { params })
      return (res.data.data || []).map((row, index) => ({ no: index + 1, ...row }))
    },
    columns: [
      ...filterExportColumnsByPermission('permintaan', PERMINTAAN_EXPORT_COLS, user),
    ],
    filename,
    sheetName: 'Daftar Permintaan',
    useWorkbook: true,
    message,
    setExporting,
  })
  const handleExport = () => runExport({
    dates: dateRangeRef.current,
    searchVal: searchRef.current,
    statusVal: statusRef.current,
    filename: 'DaftarPermintaan',
  })
  const handleMonthlyExport = () => {
    const monthStart = dayjs(`${exportYear}-${String(exportMonth).padStart(2, '0')}-01`).startOf('month')
    runExport({
      dates: [monthStart, monthStart.endOf('month')],
      filename: `Daftar_Permintaan_${exportYear}_${String(exportMonth).padStart(2, '0')}`,
    })
  }

  const statusMap = { 'Menunggu': 'warning', 'Sudah Dipesan': 'processing', 'Diterima Sebagian': 'processing', 'Sudah Diterima': 'success', 'Selesai': 'default' }

  const columns = [
    { title: 'No Barang', dataIndex: 'no_barang', key: 'no_barang', width: 180, fixed: 'left', render: v => <Text code style={{ fontSize: 12 }}>{v || '-'}</Text> },
    { title: 'Deskripsi Barang', dataIndex: 'deskripsi_barang', key: 'deskripsi_barang', width: 280, ellipsis: { showTitle: false }, render: v => <Tooltip title={v}><span>{v || '-'}</span></Tooltip> },
    { title: 'Qty PR', dataIndex: 'qty', key: 'qty', width: 100, align: 'right', render: (v, r) => `${parseFloat(v || 0).toLocaleString('id-ID')} ${r.unit || ''}` },
    { title: 'Uom PR', dataIndex: 'unit', key: 'unit', width: 90 },
    { title: 'No PR', dataIndex: 'no_permintaan', key: 'no_permintaan', width: 155, render: v => <Text strong style={{ color: '#1a73e8' }}>{v || '-'}</Text> },
    { title: 'Tgl PR', dataIndex: 'tgl_permintaan', key: 'tgl_permintaan', width: 115, render: v => v ? dayjs(v).format('DD/MM/YYYY') : '-' },
    { title: 'Deskripsi PR', dataIndex: 'deskripsi_pr', key: 'deskripsi_pr', width: 240, ellipsis: { showTitle: false }, render: v => <Tooltip title={v}><span>{v || '-'}</span></Tooltip> },
    { title: 'Status PR', dataIndex: 'status_pr', key: 'status_pr', width: 140, render: v => <Badge status={statusMap[v] || 'default'} text={v || '-'} /> },
    { title: 'Qty PO', dataIndex: 'qty_po', key: 'qty_po', width: 100, align: 'right', render: (v, r) => v === '' ? '-' : `${parseFloat(v || 0).toLocaleString('id-ID')} ${r.unit_po || ''}` },
    { title: 'Uom PO', dataIndex: 'unit_po', key: 'unit_po', width: 90, render: v => v || '-' },
    { title: 'No PO', dataIndex: 'no_po', key: 'no_po', width: 160, render: v => v ? <Text code>{v}</Text> : <Text type="secondary">-</Text> },
    { title: 'Tgl PO', dataIndex: 'tgl_po', key: 'tgl_po', width: 115, render: v => v ? dayjs(v).format('DD/MM/YYYY') : '-' },
    { title: 'Vendor', dataIndex: 'vendor', key: 'vendor', width: 210, render: v => v || '-' },
    { title: 'Harga Satuan', dataIndex: 'harga_satuan', key: 'harga_satuan', width: 145, align: 'right', render: v => v === '' ? '-' : `Rp ${parseFloat(v || 0).toLocaleString('id-ID')}` },
    { title: 'Total Pesanan', dataIndex: 'total_pesanan', key: 'total_pesanan', width: 155, align: 'right', render: v => v === '' ? '-' : `Rp ${parseFloat(v || 0).toLocaleString('id-ID')}` },
    { title: 'Status PO', dataIndex: 'status_po', key: 'status_po', width: 145, render: v => v ? <Badge status={statusMap[v] || 'default'} text={v} /> : '-' },
    { title: 'Target Diterima', dataIndex: 'target_diterima', key: 'target_diterima', width: 135, render: v => v ? dayjs(v).format('DD/MM/YYYY') : '-' },
    { title: 'Tgl Diterima', dataIndex: 'tgl_diterima', key: 'tgl_diterima', width: 125, render: v => v ? dayjs(v).format('DD/MM/YYYY') : '-' },
    { title: 'No BPB', dataIndex: 'no_bpb', key: 'no_bpb', width: 140, render: v => v || '-' },
    { title: 'Negara Pemasok', dataIndex: 'negara_pemasok', key: 'negara_pemasok', width: 140, render: v => v || '-' },
    { title: 'Kurs', dataIndex: 'kurs', key: 'kurs', width: 100, align: 'right', render: v => v === '' ? '-' : parseFloat(v || 0).toLocaleString('id-ID') },
    { title: 'Akun Persediaan', dataIndex: 'akun_persediaan', key: 'akun_persediaan', width: 220, render: v => v || '-' },
  ]
  const visibleColumns = filterColumnsByPermission('permintaan', columns, user)

  return (
    <div>
      <Row gutter={[16, 16]} style={{ marginBottom: 16 }}>
        <Col xs={24} sm={6}><Card size="small"><Statistic title="Total Permintaan" value={stats.total} prefix={<FileTextOutlined />} valueStyle={{ color: '#1a73e8' }} /></Card></Col>
        <Col xs={24} sm={6}><Card size="small"><Statistic title="Menunggu" value={stats.menunggu} prefix={<ClockCircleOutlined />} valueStyle={{ color: '#faad14' }} /></Card></Col>
        <Col xs={24} sm={6}><Card size="small"><Statistic title="Sudah Dipesan" value={stats.dipesan} prefix={<ShoppingCartOutlined />} valueStyle={{ color: '#1890ff' }} /></Card></Col>
        <Col xs={24} sm={6}><Card size="small"><Statistic title="Sudah Diterima" value={stats.diterima} prefix={<CheckCircleOutlined />} valueStyle={{ color: '#52c41a' }} /></Card></Col>
      </Row>

      <Card
        title={<span><FileTextOutlined style={{ marginRight: 8, color: '#1a73e8' }} />Daftar Permintaan</span>}
        extra={
          <Space wrap>
            <Select placeholder="Filter Status" allowClear style={{ width: 160 }} value={statusFilter || undefined}
              onChange={handleStatus}
              options={[
                { label: 'Menunggu', value: 'menunggu' },
                { label: 'Sudah Dipesan', value: 'dipesan' },
                { label: 'Sudah Diterima', value: 'diterima' },
              ]}
            />
            <RangePicker value={dateRange} format="DD/MM/YYYY" onChange={handleDate} placeholder={['Tgl Dari', 'Tgl Sampai']} style={{ width: 220 }} />
            <Search placeholder="Cari PR / PO / barang / vendor..." allowClear value={search} style={{ width: 260 }}
              prefix={<SearchOutlined />} onSearch={handleSearch}
              onChange={e => { setSearch(e.target.value); if (!e.target.value) handleSearch('') }} />
            <Select
              aria-label="Tahun export bulanan Daftar Permintaan"
              value={exportYear}
              onChange={setExportYear}
              style={{ width: 100 }}
              options={Array.from({ length: Math.max(dayjs().year() - 2023 + 1, 1) }, (_, index) => 2023 + index)
                .map(year => ({ value: year, label: String(year) }))}
            />
            <Select
              aria-label="Bulan export bulanan Daftar Permintaan"
              value={exportMonth}
              onChange={setExportMonth}
              style={{ width: 120 }}
              options={MONTH_OPTIONS}
            />
            <Button icon={<ReloadOutlined />} onClick={handleReset}>Reset</Button>
            <Button icon={<FileExcelOutlined />} loading={exporting} onClick={handleMonthlyExport}>Export Per Bulan</Button>
            <Button
              type="primary"
              icon={<FileExcelOutlined />}
              onClick={handleExport}
              loading={exporting}
              style={{ background: '#217346', borderColor: '#217346' }}
            >
              Export XLS
            </Button>
          </Space>
        }
      >
        <Table
          className="permintaan-freeze-table"
          rowKey={(r, i) => `${r.no_permintaan}-${i}`}
          columns={withTableSorters(visibleColumns)} dataSource={data} loading={loading} size="small"
          scroll={{ x: 3200, y: 'calc(100vh - 340px)' }}
          pagination={{
            ...pagination, showSizeChanger: true,
            pageSizeOptions: ['20', '50', '100'],
            showTotal: (t, range) => `${range[0]}-${range[1]} dari ~${t}`,
            onChange: (page, pageSize) => {
              pageRef.current = page; pageSizeRef.current = pageSize
              fetchData(page, pageSize, searchRef.current, dateRangeRef.current, statusRef.current)
            }
          }}
        />
      </Card>
      <style>{`
        .permintaan-freeze-table .ant-table-thead > tr > th {
          position: sticky;
          top: 0;
          z-index: 3;
        }
        .permintaan-freeze-table .ant-table-tbody > tr > td {
          color: #20243a;
        }
      `}</style>
    </div>
  )
}
