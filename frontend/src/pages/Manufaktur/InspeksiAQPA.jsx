import { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Card, DatePicker, Input, message, Space, Table } from 'antd'
import { AuditOutlined, DownloadOutlined, ReloadOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import api from '../../api/client'
import { exportRowsToXLS } from '../../utils/exportXls'

const { RangePicker } = DatePicker
const { Search } = Input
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
  { key: 'qty', title: 'Kuantitas', type: 'number', width: 110 },
  { key: 'uom', title: 'Satuan', width: 85 },
  { key: 'no_so', title: 'No. SO Terkait', width: 155 },
  { key: 'no_penerimaan', title: 'No. Penerimaan', width: 155 },
  { key: 'tgl_penerimaan', title: 'Tgl. Penerimaan', type: 'date', width: 125 },
]

const formatDate = value => value && dayjs(value).isValid() ? dayjs(value).format('DD/MM/YYYY') : '-'
const formatNumber = value => Number(value || 0).toLocaleString('id-ID', { maximumFractionDigits: 4 })
const formatCurrency = value => `Rp ${Number(value || 0).toLocaleString('id-ID', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`

export default function InspeksiAQPA() {
  const [rows, setRows] = useState([])
  const [loading, setLoading] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [connected, setConnected] = useState(true)
  const [portalMessage, setPortalMessage] = useState('')
  const [search, setSearch] = useState('')
  const [dateRange, setDateRange] = useState(getCurrentMonthRange)
  const [pagination, setPagination] = useState({ current: 1, pageSize: DEFAULT_PAGE_SIZE, total: 0 })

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
    } finally {
      setLoading(false)
    }
  }, [search, dateRange])

  useEffect(() => { fetchRows() }, [fetchRows])

  const fetchAllRows = async () => {
    const result = []
    let sourceOffset = 0
    let sourceTotal = null
    const limit = 100
    while (sourceTotal === null || sourceOffset < sourceTotal) {
      const params = { offset: sourceOffset, limit }
      if (search) params.search = search
      if (dateRange?.[0]) params.date_from = dateRange[0].format('YYYY-MM-DD')
      if (dateRange?.[1]) params.date_to = dateRange[1].format('YYYY-MM-DD')
      const response = await api.get('/api/qc/inspeksi-aqpa', { params, timeout: 90000 })
      const batch = response.data.data || []
      result.push(...batch)
      const sourceCount = Number(response.data.source_count ?? batch.length)
      sourceTotal = Number(response.data.source_total ?? response.data.total ?? 0)
      if (sourceCount <= 0) break
      sourceOffset += sourceCount
    }
    return result
  }

  const handleExport = () => exportRowsToXLS({
    fetchRows: fetchAllRows,
    columns: COLUMNS.map(({ key, title, type }) => ({ key, label: title, type })),
    filename: 'Inspeksi_AQPA_Pembelian',
    sheetName: 'Inspeksi AQPA',
    message,
    setExporting,
    loadingText: 'Mengambil seluruh data pembelian AQPA...',
    auditModule: 'qc',
    auditDescription: 'Export seluruh pembelian AQPA',
    useWorkbook: true,
  })

  return (
    <Card
      title={<span><AuditOutlined style={{ marginRight: 8, color: '#1a73e8' }} />Inspeksi AQPA</span>}
      extra={(
        <Space wrap>
          <RangePicker value={dateRange} format="DD/MM/YYYY" allowClear onChange={next => { setDateRange(next || [null, null]); fetchRows(1, pagination.pageSize, search, next || [null, null]) }} />
          <Search allowClear value={search} placeholder="Cari PO, PR, vendor, barang..." onChange={event => setSearch(event.target.value)} onSearch={value => fetchRows(1, pagination.pageSize, value.trim(), dateRange)} style={{ width: 275 }} />
          <Button icon={<ReloadOutlined />} onClick={() => fetchRows(pagination.current, pagination.pageSize)}>Muat Ulang</Button>
          <Button type="primary" icon={<DownloadOutlined />} loading={exporting} onClick={handleExport}>Export XLS</Button>
        </Space>
      )}
    >
      {(!connected || portalMessage) && <Alert type="warning" showIcon style={{ marginBottom: 16 }} message="Sumber data pembelian AQPA bermasalah" description={portalMessage || 'Periksa konfigurasi API key integrasi antara backend GTE dan backend AQPA.'} />}
      <Table
        rowKey="id"
        size="small"
        loading={loading}
        columns={COLUMNS.map(column => ({
          title: column.title,
          dataIndex: column.key,
          key: column.key,
          width: column.width,
          fixed: column.key === 'no_po' ? 'left' : undefined,
          sorter: ['no_po', 'no_pr', 'vendor', 'no_barang'].includes(column.key)
            ? (a, b) => String(a[column.key] || '').localeCompare(String(b[column.key] || ''), 'id')
            : undefined,
          render: value => {
            if (value === null || value === undefined || value === '') return '-'
            if (column.type === 'date') return formatDate(value)
            if (column.type === 'number') return formatNumber(value)
            if (column.type === 'accounting') return formatCurrency(value)
            return String(value)
          },
        }))}
        dataSource={rows}
        scroll={{ x: 2500, y: 560 }}
        pagination={{
          current: pagination.current,
          pageSize: pagination.pageSize,
          total: pagination.total,
          showSizeChanger: true,
          pageSizeOptions: ['10', '20', '50', '100'],
          showTotal: total => `${total.toLocaleString('id-ID')} baris item pembelian`,
          onChange: (page, pageSize) => fetchRows(page, pageSize),
        }}
      />
    </Card>
  )
}
