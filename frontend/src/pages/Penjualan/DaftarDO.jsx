import { useCallback, useEffect, useState } from 'react'
import { Button, Card, Col, DatePicker, Input, message, Row, Select, Space, Statistic, Table, Tag, Tooltip, Typography } from 'antd'
import { CarOutlined, DollarOutlined, DownloadOutlined, FileExcelOutlined, ReloadOutlined, SearchOutlined, SendOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import api from '../../api/client'
import { exportRowsToXLS } from '../../utils/exportXls'
import { withTableSorters } from '../../utils/tableSorters'
import { filterColumnsByPermission, filterExportColumnsByPermission } from '../../utils/columnPermissions'
import { useAuth } from '../../context/AuthContext'

const { RangePicker } = DatePicker
const { Search } = Input
const { Text } = Typography
const getCurrentMonthRange = () => [dayjs().startOf('month'), dayjs().endOf('month')]
const MONTH_OPTIONS = [
  'Januari', 'Februari', 'Maret', 'April', 'Mei', 'Juni',
  'Juli', 'Agustus', 'September', 'Oktober', 'November', 'Desember',
].map((label, index) => ({ value: index + 1, label }))

const DO_COLUMNS = [
  { key: 'no_pelanggan', label: 'No. Pelanggan' },
  { key: 'nama_pelanggan', label: 'Nama Pelanggan' },
  { key: 'no_pengiriman', label: 'No. Pengiriman' },
  { key: 'no_po', label: 'No. PO' },
  { key: 'tanggal', label: 'Tanggal', type: 'date' },
  { key: 'nilai_faktur', label: 'Nilai Faktur', type: 'accounting' },
  { key: 'status', label: 'Status' },
]

const formatCurrency = value => new Intl.NumberFormat('id-ID', {
  style: 'currency',
  currency: 'IDR',
  maximumFractionDigits: 2,
}).format(Number(value) || 0)

const columns = [
  {
    title: 'No. Pelanggan', dataIndex: 'no_pelanggan', key: 'no_pelanggan', width: 135,
    render: value => <Text code>{value || '-'}</Text>,
  },
  {
    title: 'Nama Pelanggan', dataIndex: 'nama_pelanggan', key: 'nama_pelanggan', width: 230,
    ellipsis: { showTitle: false },
    render: value => <Tooltip title={value}><span>{value || '-'}</span></Tooltip>,
  },
  {
    title: 'No. Pengiriman', dataIndex: 'no_pengiriman', key: 'no_pengiriman', width: 165,
    render: value => <Text strong style={{ color: '#1a73e8' }}>{value || '-'}</Text>,
  },
  {
    title: 'No. PO', dataIndex: 'no_po', key: 'no_po', width: 175,
    render: value => value ? <Tag color="purple">{value}</Tag> : '-',
  },
  {
    title: 'Tanggal', dataIndex: 'tanggal', key: 'tanggal', width: 120,
    render: value => value ? dayjs(value).format('DD/MM/YYYY') : '-',
  },
  {
    title: 'Nilai Faktur', dataIndex: 'nilai_faktur', key: 'nilai_faktur', width: 165, align: 'right',
    render: value => <Text strong>{formatCurrency(value)}</Text>,
  },
  {
    title: 'Status', dataIndex: 'status', key: 'status', width: 120,
    render: value => value ? <Tag color={value === 'Menunggu' ? 'orange' : 'blue'}>{value}</Tag> : '-',
  },
]

export default function DaftarDO() {
  const { user } = useAuth()
  const [data, setData] = useState([])
  const [loading, setLoading] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [summary, setSummary] = useState({ total: 0, menunggu: 0, diproses: 0, nilai: 0 })
  const [searchInput, setSearchInput] = useState('')
  const [search, setSearch] = useState('')
  const [status, setStatus] = useState('Menunggu')
  const [dateRange, setDateRange] = useState(getCurrentMonthRange)
  const [exportYear, setExportYear] = useState(dayjs().year())
  const [exportMonth, setExportMonth] = useState(dayjs().month() + 1)
  const [pagination, setPagination] = useState({ current: 1, pageSize: 20, total: 0 })
  const token = localStorage.getItem('token')

  const fetchData = useCallback(async (page = 1, pageSize = 20) => {
    setLoading(true)
    try {
      const params = {
        offset: (page - 1) * pageSize,
        limit: pageSize,
        status,
      }
      if (search) params.search = search
      if (dateRange[0]) params.date_from = dateRange[0].format('YYYY-MM-DD')
      if (dateRange[1]) params.date_to = dateRange[1].format('YYYY-MM-DD')
      const response = await api.get('/api/penjualan-daftar-do', {
        params,
        headers: { Authorization: `Bearer ${token}` },
      })
      setData(response.data.data || [])
      setSummary(response.data.summary || { total: response.data.total || 0, menunggu: 0, diproses: 0, nilai: 0 })
      setPagination(previous => ({ ...previous, current: page, pageSize, total: response.data.total || 0 }))
    } catch (error) {
      console.error('Gagal memuat Daftar DO:', error)
      setSummary({ total: 0, menunggu: 0, diproses: 0, nilai: 0 })
      message.error(error.response?.data?.message || 'Gagal memuat Daftar DO')
    } finally {
      setLoading(false)
    }
  }, [dateRange, search, status, token])

  useEffect(() => {
    fetchData(pagination.current, pagination.pageSize)
  }, [fetchData, pagination.current, pagination.pageSize])

  const applySearch = value => {
    setSearchInput(value)
    setSearch(value.trim())
    setPagination(previous => ({ ...previous, current: 1 }))
  }

  const handleReset = () => {
    setSearchInput('')
    setSearch('')
    setStatus('Menunggu')
    setDateRange(getCurrentMonthRange())
    setPagination(previous => ({ ...previous, current: 1 }))
  }

  const exportWithFilters = ({ dateFrom, dateTo, filename }) => {
    const params = { status }
    if (search) params.search = search
    if (dateFrom) params.date_from = dateFrom.format('YYYY-MM-DD')
    if (dateTo) params.date_to = dateTo.format('YYYY-MM-DD')
    exportRowsToXLS({
      fetchRows: async () => {
        const response = await api.get('/api/penjualan-daftar-do/export', {
          params,
          headers: { Authorization: `Bearer ${token}` },
        })
        return response.data.data || []
      },
      columns: filterExportColumnsByPermission('penjualan_do', DO_COLUMNS, user),
      filename,
      sheetName: 'Daftar DO',
      useWorkbook: true,
      message,
      setExporting,
      loadingText: 'Mengambil semua data DO sesuai filter...',
    })
  }

  const handleExport = () => exportWithFilters({
    dateFrom: dateRange[0],
    dateTo: dateRange[1],
    filename: 'Daftar_DO',
  })

  const handleMonthlyExport = () => {
    const monthStart = dayjs(`${exportYear}-${String(exportMonth).padStart(2, '0')}-01`).startOf('month')
    exportWithFilters({
      dateFrom: monthStart,
      dateTo: monthStart.endOf('month'),
      filename: `Daftar_DO_${exportYear}_${String(exportMonth).padStart(2, '0')}`,
    })
  }

  const visibleColumns = filterColumnsByPermission('penjualan_do', columns, user)

  return (
    <Card
      className="sales-do-card"
      title={<span><SendOutlined style={{ marginRight: 8, color: '#1a73e8' }} />Daftar DO</span>}
      extra={(
        <Space wrap className="sales-do-toolbar">
          <RangePicker
            value={dateRange}
            format="DD/MM/YYYY"
            onChange={range => { setDateRange(range || [null, null]); setPagination(previous => ({ ...previous, current: 1 })) }}
            placeholder={['Tanggal Dari', 'Tanggal Sampai']}
            allowClear
          />
          <Search
            allowClear
            value={searchInput}
            placeholder="Cari No. DO, PO, pelanggan..."
            prefix={<SearchOutlined />}
            onChange={event => {
              setSearchInput(event.target.value)
              if (!event.target.value) applySearch('')
            }}
            onSearch={applySearch}
          />
          <Select
            value={status}
            onChange={value => { setStatus(value); setPagination(previous => ({ ...previous, current: 1 })) }}
            options={[
              { value: 'all', label: 'Semua Status' },
              { value: 'Menunggu', label: 'Menunggu' },
              { value: 'Diproses', label: 'Diproses' },
            ]}
            style={{ width: 145 }}
          />
          <Select
            aria-label="Tahun ekspor bulanan Daftar DO"
            value={exportYear}
            onChange={setExportYear}
            style={{ width: 100 }}
            options={Array.from({ length: Math.max(dayjs().year() - 2023 + 1, 1) }, (_, index) => 2023 + index)
              .map(year => ({ value: year, label: String(year) }))}
          />
          <Select
            aria-label="Bulan ekspor bulanan Daftar DO"
            value={exportMonth}
            onChange={setExportMonth}
            style={{ width: 120 }}
            options={MONTH_OPTIONS}
          />
          <Button icon={<ReloadOutlined />} onClick={() => fetchData(1, pagination.pageSize)}>Muat Ulang</Button>
          <Button icon={<FileExcelOutlined />} loading={exporting} onClick={handleMonthlyExport}>Export Per Bulan</Button>
          <Button type="primary" icon={<DownloadOutlined />} loading={exporting} onClick={handleExport}>Export XLS</Button>
        </Space>
      )}
    >
      <Row gutter={[10, 10]} style={{ marginBottom: 14 }}>
        <Col xs={12} sm={6}>
          <Card size="small"><Statistic title="Total DO" value={summary.total} prefix={<CarOutlined />} /></Card>
        </Col>
        <Col xs={12} sm={6}>
          <Card size="small"><Statistic title="Menunggu" value={summary.menunggu} valueStyle={{ color: '#d48806' }} /></Card>
        </Col>
        <Col xs={12} sm={6}>
          <Card size="small"><Statistic title="Diproses" value={summary.diproses} valueStyle={{ color: '#1677ff' }} /></Card>
        </Col>
        <Col xs={12} sm={6}>
          <Card size="small"><Statistic title="Total Nilai Faktur" value={summary.nilai} prefix={<DollarOutlined />} precision={0} formatter={value => `Rp ${Number(value || 0).toLocaleString('id-ID')}`} /></Card>
        </Col>
      </Row>
      <Table
        className="sales-freeze-table"
        rowKey="no_pengiriman"
        columns={withTableSorters(visibleColumns)}
        dataSource={data}
        loading={loading}
        size="small"
        scroll={{ x: 1110, y: 'calc(100vh - 320px)' }}
        pagination={{
          ...pagination,
          showSizeChanger: true,
          pageSizeOptions: ['20', '50', '100', '200'],
          showTotal: total => `${total} DO`,
          onChange: (page, pageSize) => setPagination(previous => ({ ...previous, current: page, pageSize })),
        }}
      />
    </Card>
  )
}
