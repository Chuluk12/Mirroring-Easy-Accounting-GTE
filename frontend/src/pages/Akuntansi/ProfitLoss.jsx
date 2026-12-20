import { useCallback, useEffect, useRef, useState } from 'react'
import {
  Button, Card, Col, DatePicker, Input, message, Row, Select,
  Popover, Space, Statistic, Table, Tag, Tooltip, Typography,
} from 'antd'
import {
  ArrowDownOutlined, ArrowUpOutlined, FileExcelOutlined,
  FileSearchOutlined, ReloadOutlined, SearchOutlined,
} from '@ant-design/icons'
import dayjs from 'dayjs'
import api from '../../api/client'
import { downloadWorkbookXLS } from '../../utils/exportXls'
import { withTableSorters } from '../../utils/tableSorters'
import { useAuth } from '../../context/AuthContext'
import { filterColumnsByPermission, filterExportColumnsByPermission } from '../../utils/columnPermissions'
import useVisiblePolling from '../../hooks/useVisiblePolling'

const { RangePicker } = DatePicker
const { Search } = Input
const { Text, Title } = Typography
const DEFAULT_PAGE_SIZE = 20
const MONTH_OPTIONS = [
  'Januari', 'Februari', 'Maret', 'April', 'Mei', 'Juni',
  'Juli', 'Agustus', 'September', 'Oktober', 'November', 'Desember',
].map((label, index) => ({ value: index + 1, label }))

const getCurrentMonthRange = () => [dayjs().startOf('month'), dayjs().endOf('month')]

const EXPORT_COLUMNS = [
  { key: 'no', label: 'No', type: 'number' },
  { key: 'customer', label: 'Customer' },
  { key: 'no_faktur', label: 'No Faktur' },
  { key: 'no_do', label: 'No DO' },
  { key: 'no_so', label: 'No SO' },
  { key: 'no_po', label: 'No PO' },
  { key: 'tgl_faktur', label: 'Tgl Faktur', type: 'date' },
  { key: 'no_barang', label: 'No Barang' },
  { key: 'code_product', label: 'Code Product', permissionKey: 'no_barang' },
  { key: 'deskripsi_barang', label: 'Deskripsi Barang' },
  { key: 'qty', label: 'Qty', type: 'number' },
  { key: 'satuan', label: 'Satuan' },
  { key: 'harga_satuan', label: 'Harga Satuan', type: 'accounting' },
  { key: 'jumlah', label: 'Jumlah', type: 'accounting' },
  { key: 'hpp', label: 'HPP', type: 'accounting' },
  { key: 'biaya_formula', label: 'Biaya Formula (Estimasi)', type: 'accounting' },
  { key: 'no_formula', label: 'No Formula' },
  { key: 'biaya_pengeluaran_spm', label: 'Biaya Pengeluaran (SPM/FIFO)', type: 'accounting' },
  { key: 'biaya_pengeluaran_sumber', label: 'Sumber Biaya Pengeluaran' },
  { key: 'biaya_spm_aktual_export', label: 'Biaya SPM Aktual', type: 'accounting' },
  { key: 'biaya_fifo_fallback_export', label: 'Biaya FIFO Fallback', type: 'accounting' },
  { key: 'laba_rugi', label: 'Laba/Rugi', type: 'accounting' },
  { key: 'persen', label: '%', type: 'percent' },
  { key: 'reff_hpp', label: 'Reff HPP' },
  { key: 'no_spk', label: 'No SPK' },
  { key: 'no_pengeluaran_spm', label: 'No Pengeluaran Material (SPM)' },
  { key: 'remarks', label: 'Remarks' },
]

const emptySummary = {
  total_rows: 0,
  total_qty: 0,
  total_jumlah: 0,
  total_hpp: 0,
  total_biaya_formula: 0,
  rows_with_formula: 0,
  total_biaya_pengeluaran_spm: 0,
  rows_with_spm: 0,
  laba_rugi: 0,
  margin_pct: 0,
}

const formatQty = value => Number(value || 0).toLocaleString('id-ID', { maximumFractionDigits: 4 })
const formatNumber = (value, digits = 2) => Number(value || 0).toLocaleString('id-ID', { maximumFractionDigits: digits })
const formatCurrency = value => new Intl.NumberFormat('id-ID', {
  style: 'currency',
  currency: 'IDR',
  maximumFractionDigits: 0,
}).format(value || 0)

export default function ProfitLoss() {
  const { user } = useAuth()
  const [data, setData] = useState([])
  const [summary, setSummary] = useState(emptySummary)
  const [loading, setLoading] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [search, setSearch] = useState('')
  const [marginFilter, setMarginFilter] = useState('')
  const [dateRange, setDateRange] = useState(getCurrentMonthRange)
  const [exportYear, setExportYear] = useState(dayjs().year())
  const [exportMonth, setExportMonth] = useState(dayjs().month() + 1)
  const [pagination, setPagination] = useState({ current: 1, pageSize: DEFAULT_PAGE_SIZE, total: 0 })

  const searchRef = useRef('')
  const marginFilterRef = useRef('')
  const dateRangeRef = useRef(getCurrentMonthRange())
  const pageRef = useRef(1)
  const pageSizeRef = useRef(DEFAULT_PAGE_SIZE)

  const fetchData = useCallback(async (
    page = 1,
    pageSize = DEFAULT_PAGE_SIZE,
    searchVal = '',
    dates = getCurrentMonthRange(),
    marginVal = '',
    showLoading = true,
  ) => {
    if (showLoading) setLoading(true)
    try {
      const params = { offset: (page - 1) * pageSize, limit: pageSize }
      if (searchVal) params.search = searchVal
      if (dates?.[0]) params.date_from = dates[0].format('YYYY-MM-DD')
      if (dates?.[1]) params.date_to = dates[1].format('YYYY-MM-DD')
      if (marginVal) params.margin_filter = marginVal

      const res = await api.get('/api/profit-loss', { params })
      if (res.data.error) message.warning(`Profit & Loss backend: ${res.data.error}`)
      setData(res.data.data || [])
      setSummary({ ...emptySummary, ...(res.data.summary || {}) })
      setPagination(prev => ({
        ...prev,
        current: page,
        pageSize,
        total: res.data.total || 0,
      }))
    } catch (error) {
      message.error(error.response?.data?.message || 'Gagal memuat Profit & Loss')
    } finally {
      if (showLoading) setLoading(false)
    }
  }, [])

  useEffect(() => {
    fetchData(1, DEFAULT_PAGE_SIZE, '', dateRangeRef.current, marginFilterRef.current)
  }, [fetchData])

  useVisiblePolling(() => {
    fetchData(pageRef.current, pageSizeRef.current, searchRef.current, dateRangeRef.current, marginFilterRef.current, false)
  }, 30000)

  const handleSearch = value => {
    searchRef.current = value
    setSearch(value)
    pageRef.current = 1
    fetchData(1, pageSizeRef.current, value, dateRangeRef.current, marginFilterRef.current)
  }

  const handleDate = dates => {
    const nextDates = dates || [null, null]
    dateRangeRef.current = nextDates
    setDateRange(nextDates)
    pageRef.current = 1
    fetchData(1, pageSizeRef.current, searchRef.current, nextDates, marginFilterRef.current)
  }

  const handleTableChange = (pager, filters) => {
    const nextMarginFilter = (filters?.persen || [])[0] || ''
    const nextPage = pager?.current || 1
    const nextPageSize = pager?.pageSize || pageSizeRef.current

    marginFilterRef.current = nextMarginFilter
    setMarginFilter(nextMarginFilter)
    pageRef.current = nextPage
    pageSizeRef.current = nextPageSize
    fetchData(nextPage, nextPageSize, searchRef.current, dateRangeRef.current, nextMarginFilter)
  }

  const handleReset = () => {
    const currentMonth = getCurrentMonthRange()
    searchRef.current = ''
    marginFilterRef.current = ''
    dateRangeRef.current = currentMonth
    pageRef.current = 1
    pageSizeRef.current = DEFAULT_PAGE_SIZE
    setSearch('')
    setMarginFilter('')
    setDateRange(currentMonth)
    fetchData(1, DEFAULT_PAGE_SIZE, '', currentMonth, '')
  }

  const exportWorkbook = async ({ params, filename, description, loadingText }) => {
    setExporting(true)
    message.loading({ content: loadingText, key: 'profit-loss-export', duration: 0 })
    try {
      const response = await api.get('/api/profit-loss/export', { params, timeout: 90000 })
      const rows = (response.data.data || []).map((row, index) => ({
        no: index + 1,
        ...row,
        biaya_spm_aktual_export: row.biaya_pengeluaran_sumber === 'SPM' ? Number(row.biaya_pengeluaran_spm || 0) : 0,
        biaya_fifo_fallback_export: row.biaya_pengeluaran_sumber === 'FIFO' ? Number(row.biaya_pengeluaran_spm || 0) : 0,
      }))
      if (!rows.length) {
        message.warning({ content: 'Tidak ada data Profit & Loss untuk diekspor', key: 'profit-loss-export' })
        return
      }
      const detailResponse = await api.post('/api/profit-loss/export-details', {
        rows: rows.map(row => ({
          no: row.no,
          row_key: row.row_key,
          no_faktur: row.no_faktur,
          tgl_faktur: row.tgl_faktur,
          no_do: row.no_do,
          no_so: row.no_so,
          no_po: row.no_po,
          no_barang: row.no_barang,
          deskripsi_barang: row.deskripsi_barang,
          qty: row.qty,
          hpp: row.hpp,
          biaya_formula: row.biaya_formula,
          biaya_pengeluaran_spm: row.biaya_pengeluaran_spm,
        })),
      }, { timeout: 180000 })
      const mainColumns = [
        EXPORT_COLUMNS[0],
        ...filterExportColumnsByPermission('profit_loss', EXPORT_COLUMNS.slice(1), user),
      ]
      const materialColumns = [
        { key: 'no', label: 'No Baris', type: 'number' },
        { key: 'no_faktur', label: 'No Faktur' },
        { key: 'tgl_faktur', label: 'Tanggal Faktur', type: 'date' },
        { key: 'no_do', label: 'No DO' },
        { key: 'no_so', label: 'No SO' },
        { key: 'no_po', label: 'No PO' },
        { key: 'no_barang_jadi', label: 'No Barang Jadi' },
        { key: 'deskripsi_barang_jadi', label: 'Deskripsi Barang Jadi' },
        { key: 'qty_terjual', label: 'Qty Terjual', type: 'number' },
        { key: 'hpp_terjual', label: 'HPP FIFO per Baris', type: 'accounting' },
        { key: 'reff_hpp_fifo', label: 'Referensi GP pada FIFO' },
        { key: 'qty_layer_fifo', label: 'Qty Layer FIFO', type: 'number' },
        { key: 'hpp_satuan_fifo', label: 'HPP per Unit FIFO', type: 'accounting' },
        { key: 'no_spk', label: 'No SPK Sumber' },
        { key: 'material_no', label: 'No Material' },
        { key: 'material_name', label: 'Nama Material' },
        { key: 'formula_qty_per_spk', label: 'Qty Formula untuk Qty SPK', type: 'number' },
        { key: 'qty_spk', label: 'Qty Material pada SPK', type: 'number' },
        { key: 'qty_material_untuk_penjualan', label: 'Alokasi Qty untuk Penjualan', type: 'number' },
        { key: 'unit', label: 'Satuan' },
        { key: 'formula_cost_per_spk', label: 'Biaya Formula Material untuk Qty SPK', type: 'accounting' },
        { key: 'biaya_formula_untuk_penjualan', label: 'Estimasi Formula/BOM ke Penjualan', type: 'accounting' },
        { key: 'spk_cost_per_spk', label: 'Biaya Material pada SPK', type: 'accounting' },
        { key: 'biaya_material_untuk_penjualan', label: 'Biaya Material SPK (Prorata Qty FIFO)', type: 'accounting' },
        { key: 'sumber_biaya_alokasi', label: 'Dasar Alokasi Biaya' },
        { key: 'spm_cost_per_spk', label: 'Alokasi Biaya SPM Aktual', type: 'accounting' },
        { key: 'status_sumber', label: 'Keterangan Sumber' },
      ]
      const productionColumns = [
        { key: 'no', label: 'No Baris', type: 'number' },
        { key: 'no_faktur', label: 'No Faktur' },
        { key: 'tgl_faktur', label: 'Tanggal Faktur', type: 'date' },
        { key: 'no_do', label: 'No DO' },
        { key: 'no_so', label: 'No SO' },
        { key: 'no_po', label: 'No PO' },
        { key: 'no_barang_jadi', label: 'No Barang Jadi' },
        { key: 'deskripsi_barang_jadi', label: 'Deskripsi Barang Jadi' },
        { key: 'qty_terjual', label: 'Qty Terjual', type: 'number' },
        { key: 'hpp_terjual', label: 'HPP FIFO per Baris', type: 'accounting' },
        { key: 'reff_hpp_fifo', label: 'Referensi GP pada FIFO' },
        { key: 'qty_layer_fifo', label: 'Qty Layer FIFO', type: 'number' },
        { key: 'hpp_satuan_fifo', label: 'HPP per Unit FIFO', type: 'accounting' },
        { key: 'no_spk', label: 'No SPK Sumber' },
        { key: 'cost_no', label: 'No Biaya' },
        { key: 'deskripsi_biaya', label: 'Deskripsi Biaya Produksi' },
        { key: 'kategori', label: 'Kategori' },
        { key: 'formula_qty', label: 'Qty Formula untuk Qty SPK', type: 'number' },
        { key: 'qty_spk', label: 'Qty pada SPK', type: 'number' },
        { key: 'qty_untuk_penjualan', label: 'Alokasi Qty untuk Penjualan', type: 'number' },
        { key: 'biaya_per_unit_formula', label: 'Biaya per Unit Formula', type: 'accounting' },
        { key: 'biaya_per_unit_spk', label: 'Biaya per Unit SPK', type: 'accounting' },
        { key: 'biaya_formula_per_spk', label: 'Biaya Formula untuk Qty SPK', type: 'accounting' },
        { key: 'biaya_formula_untuk_penjualan', label: 'Estimasi Formula/BOM ke Penjualan', type: 'accounting' },
        { key: 'biaya_spk_per_spk', label: 'Biaya Produksi pada SPK', type: 'accounting' },
        { key: 'biaya_produksi_untuk_penjualan', label: 'Biaya Produksi SPK (Prorata Qty FIFO)', type: 'accounting' },
        { key: 'sumber_biaya_alokasi', label: 'Dasar Alokasi Biaya' },
        { key: 'status_sumber', label: 'Keterangan Sumber' },
      ]
      const rowNumberByKey = new Map(rows.map(row => [String(row.row_key || ''), row.no]))
      const attachExportRowNumber = detailRow => ({
        ...detailRow,
        no: rowNumberByKey.get(String(detailRow.row_key || '')) ?? detailRow.no,
      })
      const materialRows = (detailResponse.data.material_rows || []).map(attachExportRowNumber)
      const productionRows = (detailResponse.data.production_rows || []).map(attachExportRowNumber)
      const profitLossHppColumn = mainColumns.findIndex(column => column.key === 'hpp') + 1
      const profitLossFormulaColumn = mainColumns.findIndex(column => column.key === 'biaya_formula') + 1
      const profitLossIssueColumn = mainColumns.findIndex(column => column.key === 'biaya_pengeluaran_spm') + 1
      const profitLossSpmActualColumn = mainColumns.findIndex(column => column.key === 'biaya_spm_aktual_export') + 1
      const profitLossFifoFallbackColumn = mainColumns.findIndex(column => column.key === 'biaya_fifo_fallback_export') + 1
      const materialCostColumn = materialColumns.findIndex(column => column.key === 'biaya_material_untuk_penjualan') + 1
      const materialFormulaColumn = materialColumns.findIndex(column => column.key === 'biaya_formula_untuk_penjualan') + 1
      const materialIssueColumn = materialColumns.findIndex(column => column.key === 'spm_cost_per_spk') + 1
      const materialFifoHppColumn = materialColumns.findIndex(column => column.key === 'hpp_terjual') + 1
      const productionCostColumn = productionColumns.findIndex(column => column.key === 'biaya_produksi_untuk_penjualan') + 1
      const productionFormulaColumn = productionColumns.findIndex(column => column.key === 'biaya_formula_untuk_penjualan') + 1
      const productionFifoHppColumn = productionColumns.findIndex(column => column.key === 'hpp_terjual') + 1
      const detailSumExpression = (sheetName, detailRows, columnIndex, rowNo) => {
        const matchingIndexes = []
        detailRows.forEach((detailRow, index) => {
          if (String(detailRow.no ?? '') === String(rowNo ?? '')) {
            matchingIndexes.push(index + 2)
          }
        })
        if (!matchingIndexes.length) return '0'
        const ranges = []
        let start = matchingIndexes[0]
        let end = start
        for (const current of matchingIndexes.slice(1)) {
          if (current === end + 1) {
            end = current
            continue
          }
          ranges.push(start === end
            ? `${sheetName}!R${start}C${columnIndex}`
            : `${sheetName}!R${start}C${columnIndex}:R${end}C${columnIndex}`)
          start = end = current
        }
        ranges.push(start === end
          ? `${sheetName}!R${start}C${columnIndex}`
          : `${sheetName}!R${start}C${columnIndex}:R${end}C${columnIndex}`)
        return ranges.length === 1 ? ranges[0] : `SUM(${ranges.join(',')})`
      }
      const reconciliationColumns = [
        { key: 'no', label: 'No Baris' },
        { key: 'no_so', label: 'No SO' },
        { key: 'no_faktur', label: 'No Faktur' },
        { key: 'no_barang', label: 'No Barang' },
        { key: 'hpp_profit_loss', label: 'HPP Profit Loss', type: 'formula', styleId: 'Accounting' },
        { key: 'hpp_fifo', label: 'Total Rincian HPP FIFO', type: 'formula', styleId: 'Accounting' },
        { key: 'selisih_fifo', label: 'Selisih HPP vs FIFO', type: 'formula', styleId: 'Accounting' },
        { key: 'status_fifo', label: 'Status FIFO', type: 'formula', resultType: 'String', cachedValue: 'CEK' },
        { key: 'hpp_material', label: 'Biaya Material SPK Aktual', type: 'formula', styleId: 'Accounting' },
        { key: 'hpp_produksi', label: 'Biaya Produksi SPK Aktual', type: 'formula', styleId: 'Accounting' },
        { key: 'total_rincian', label: 'Total Material + Produksi SPK', type: 'formula', styleId: 'Accounting' },
        { key: 'selisih', label: 'Selisih HPP vs Biaya SPK', type: 'formula', styleId: 'Accounting' },
        { key: 'status_rekonsiliasi', label: 'Status SPK vs HPP', type: 'formula', resultType: 'String', cachedValue: 'CEK' },
        { key: 'formula_profit_loss', label: 'Biaya Formula Profit Loss', type: 'formula', styleId: 'Accounting' },
        { key: 'formula_material', label: 'Formula Material', type: 'formula', styleId: 'Accounting' },
        { key: 'formula_produksi', label: 'Formula Biaya Produksi', type: 'formula', styleId: 'Accounting' },
        { key: 'total_formula_rincian', label: 'Total Rincian Formula', type: 'formula', styleId: 'Accounting' },
        { key: 'selisih_formula', label: 'Selisih Formula', type: 'formula', styleId: 'Accounting' },
        { key: 'status_formula', label: 'Status Formula', type: 'formula', resultType: 'String', cachedValue: 'CEK' },
        { key: 'pengeluaran_profit_loss', label: 'Pengeluaran Profit Loss (SPM/FIFO)', type: 'formula', styleId: 'Accounting' },
        { key: 'pengeluaran_spm_profit_loss', label: 'SPM Aktual Profit Loss', type: 'formula', styleId: 'Accounting' },
        { key: 'pengeluaran_material', label: 'Rincian Biaya SPM Aktual', type: 'formula', styleId: 'Accounting' },
        { key: 'selisih_pengeluaran_spm', label: 'Selisih SPM Aktual', type: 'formula', styleId: 'Accounting' },
        { key: 'status_pengeluaran_spm', label: 'Status SPM Aktual', type: 'formula', resultType: 'String', cachedValue: 'CEK' },
        { key: 'pengeluaran_fifo_fallback', label: 'Fallback FIFO Profit Loss', type: 'formula', styleId: 'Accounting' },
      ]
      const reconciliationRows = rows.map((row, index) => {
        const excelRow = index + 2
        const materialHpp = detailSumExpression('Material', materialRows, materialFifoHppColumn, row.no)
        const productionHpp = detailSumExpression("'Biaya Produksi'", productionRows, productionFifoHppColumn, row.no)
        return {
          no: row.no,
          no_so: row.no_so || '',
          no_faktur: row.no_faktur || '',
          no_barang: row.no_barang || '',
          hpp_profit_loss: `='Profit Loss'!R${excelRow}C${profitLossHppColumn}`,
          hpp_fifo: `=${materialHpp}+${productionHpp}`,
          selisih_fifo: '=RC5-RC6',
          status_fifo: '=IF(ABS(RC7)<0.01,"COCOK","CEK")',
          hpp_material: `=${detailSumExpression('Material', materialRows, materialCostColumn, row.no)}`,
          hpp_produksi: `=${detailSumExpression("'Biaya Produksi'", productionRows, productionCostColumn, row.no)}`,
          total_rincian: '=RC9+RC10',
          selisih: '=RC5-RC11',
          status_rekonsiliasi: '=IF(ABS(RC12)<0.01,"COCOK","CEK")',
          formula_profit_loss: `='Profit Loss'!R${excelRow}C${profitLossFormulaColumn}`,
          formula_material: `=${detailSumExpression('Material', materialRows, materialFormulaColumn, row.no)}`,
          formula_produksi: `=${detailSumExpression("'Biaya Produksi'", productionRows, productionFormulaColumn, row.no)}`,
          total_formula_rincian: '=RC15+RC16',
          selisih_formula: '=RC14-RC17',
          status_formula: '=IF(ABS(RC18)<0.01,"COCOK","CEK")',
          pengeluaran_profit_loss: `='Profit Loss'!R${excelRow}C${profitLossIssueColumn}`,
          pengeluaran_spm_profit_loss: `='Profit Loss'!R${excelRow}C${profitLossSpmActualColumn}`,
          pengeluaran_material: `=${detailSumExpression('Material', materialRows, materialIssueColumn, row.no)}`,
          selisih_pengeluaran_spm: '=RC21-RC22',
          status_pengeluaran_spm: '=IF(ABS(RC23)<0.01,"COCOK","CEK")',
          pengeluaran_fifo_fallback: `='Profit Loss'!R${excelRow}C${profitLossFifoFallbackColumn}`,
        }
      })
      downloadWorkbookXLS([
        { name: 'Profit Loss', columns: mainColumns, rows },
        { name: 'Material', columns: materialColumns, rows: materialRows },
        { name: 'Biaya Produksi', columns: productionColumns, rows: productionRows },
        { name: 'Rekonsiliasi Biaya', columns: reconciliationColumns, rows: reconciliationRows },
      ], filename)
      try {
        await api.post('/api/audit/event', {
          action: 'export', module: 'profit_loss', description,
          metadata: { filename, rows: rows.length, material_rows: materialRows.length, production_rows: productionRows.length },
        })
      } catch { /* Audit failure does not block an export. */ }
      message.success({ content: `${rows.length} baris Profit & Loss beserta rincian berhasil diekspor`, key: 'profit-loss-export' })
    } catch (error) {
      message.error({ content: error.response?.data?.message || 'Gagal mengekspor Profit & Loss beserta rinciannya', key: 'profit-loss-export' })
    } finally {
      setExporting(false)
    }
  }

  const handleExport = () => {
    const params = {}
    if (searchRef.current) params.search = searchRef.current
    if (dateRangeRef.current?.[0]) params.date_from = dateRangeRef.current[0].format('YYYY-MM-DD')
    if (dateRangeRef.current?.[1]) params.date_to = dateRangeRef.current[1].format('YYYY-MM-DD')
    if (marginFilterRef.current) params.margin_filter = marginFilterRef.current
    return exportWorkbook({ params, filename: 'ProfitLoss', description: 'Export Profit & Loss beserta rincian material dan biaya produksi', loadingText: 'Mengambil data Profit & Loss dan rincian HPP...' })
  }

  const handleMonthlyExport = () => {
    const monthStart = dayjs(`${exportYear}-${String(exportMonth).padStart(2, '0')}-01`).startOf('month')
    const monthEnd = monthStart.endOf('month')
    const monthLabel = MONTH_OPTIONS[exportMonth - 1]?.label || monthStart.format('MMMM')
    return exportWorkbook({
      params: { date_from: monthStart.format('YYYY-MM-DD'), date_to: monthEnd.format('YYYY-MM-DD') },
      filename: `ProfitLoss_${exportYear}_${String(exportMonth).padStart(2, '0')}`,
      description: `Export Profit & Loss ${monthLabel} ${exportYear} beserta rincian material dan biaya produksi`,
      loadingText: `Mengambil data Profit & Loss dan rincian HPP bulan ${monthLabel} ${exportYear}...`,
    })
  }

  const handleRemarkChange = (rowKey, value) => {
    setData(rows => rows.map(row => (
      row.row_key === rowKey ? { ...row, remarks: value } : row
    )))
  }

  const handleRemarkSave = async (record) => {
    try {
      await api.post('/api/profit-loss/remarks', {
        row_key: record.row_key,
        remarks: record.remarks || '',
      })
    } catch (error) {
      message.error(error.response?.data?.message || 'Gagal menyimpan remarks')
    }
  }

  const renderFifoDetails = details => (
    <div style={{ width: 560, maxWidth: '70vw' }}>
      <Table
        size="small"
        rowKey={(row, index) => `${row.source_itemhist_id || row.ref_no}-${index}`}
        dataSource={details || []}
        pagination={false}
        scroll={{ x: 540 }}
        columns={[
          {
            title: 'Tanggal',
            dataIndex: 'tanggal',
            key: 'tanggal',
            width: 95,
            render: value => value ? dayjs(value).format('DD/MM/YYYY') : '-',
          },
          {
            title: 'Ref',
            dataIndex: 'ref_no',
            key: 'ref_no',
            width: 145,
            render: (value, row) => (
              <Tag color={row.ref_type === 'ADJ' ? 'orange' : row.ref_type === 'Penerimaan' ? 'blue' : 'cyan'}>
                {value || row.ref_type || 'FIFO'}
              </Tag>
            ),
          },
          {
            title: 'No SPK',
            dataIndex: 'no_spk',
            key: 'no_spk',
            width: 135,
            render: value => value || '-',
          },
          {
            title: 'Qty',
            dataIndex: 'qty',
            key: 'qty',
            width: 80,
            align: 'right',
            render: value => formatQty(value),
          },
          {
            title: 'HPP Satuan',
            dataIndex: 'hpp_satuan',
            key: 'hpp_satuan',
            width: 120,
            align: 'right',
            render: value => `Rp ${formatNumber(value, 4)}`,
          },
          {
            title: 'Total',
            dataIndex: 'hpp_total',
            key: 'hpp_total',
            width: 115,
            align: 'right',
            render: value => formatCurrency(value),
          },
        ]}
      />
    </div>
  )

  const columns = [
    {
      title: 'Customer',
      dataIndex: 'customer',
      key: 'customer',
      width: 190,
      fixed: 'left',
      ellipsis: { showTitle: false },
      render: value => value ? <Tooltip title={value}><Text strong>{value}</Text></Tooltip> : '-',
    },
    {
      title: 'No Faktur',
      dataIndex: 'no_faktur',
      key: 'no_faktur',
      width: 150,
      fixed: 'left',
      render: value => <Text code>{value || '-'}</Text>,
    },
    {
      title: 'No DO',
      dataIndex: 'no_do',
      key: 'no_do',
      width: 145,
      render: value => value ? <Tag color="purple">{value}</Tag> : '-',
    },
    {
      title: 'No SO',
      dataIndex: 'no_so',
      key: 'no_so',
      width: 145,
      render: value => value ? <Tag color="geekblue">{value}</Tag> : '-',
    },
    {
      title: 'No PO',
      dataIndex: 'no_po',
      key: 'no_po',
      width: 150,
      ellipsis: { showTitle: false },
      render: value => value ? <Tooltip title={value}><Tag color="blue">{value}</Tag></Tooltip> : '-',
    },
    {
      title: 'Tgl Faktur',
      dataIndex: 'tgl_faktur',
      key: 'tgl_faktur',
      width: 112,
      render: value => value ? dayjs(value).format('DD/MM/YYYY') : '-',
    },
    {
      title: 'No Barang',
      dataIndex: 'no_barang',
      key: 'no_barang',
      width: 190,
      ellipsis: { showTitle: false },
      render: value => <Tooltip title={value}><Text>{value || '-'}</Text></Tooltip>,
    },
    {
      title: 'Code Product',
      dataIndex: 'code_product',
      key: 'code_product',
      permissionKey: 'no_barang',
      width: 150,
      render: value => value || '-',
    },
    {
      title: 'Deskripsi Barang',
      dataIndex: 'deskripsi_barang',
      key: 'deskripsi_barang',
      width: 260,
      ellipsis: { showTitle: false },
      render: value => value ? <Tooltip title={value}><Text>{value}</Text></Tooltip> : '-',
    },
    {
      title: 'Qty',
      dataIndex: 'qty',
      key: 'qty',
      width: 100,
      align: 'right',
      render: value => formatQty(value),
    },
    {
      title: 'Satuan',
      dataIndex: 'satuan',
      key: 'satuan',
      width: 90,
      render: value => value || '-',
    },
    {
      title: 'Harga Satuan',
      dataIndex: 'harga_satuan',
      key: 'harga_satuan',
      width: 150,
      align: 'right',
      render: value => formatCurrency(value),
    },
    {
      title: 'Jumlah',
      dataIndex: 'jumlah',
      key: 'jumlah',
      width: 150,
      align: 'right',
      render: value => <Text strong style={{ color: '#00a92f' }}>{formatCurrency(value)}</Text>,
    },
    {
      title: 'HPP',
      dataIndex: 'hpp',
      key: 'hpp',
      width: 150,
      align: 'right',
      render: value => <Text strong style={{ color: '#ff7a00' }}>{formatCurrency(value)}</Text>,
    },
    {
      title: 'Biaya Formula (Estimasi)',
      dataIndex: 'biaya_formula',
      key: 'biaya_formula',
      width: 205,
      align: 'right',
      render: (value, record) => value == null ? '-' : (
        <Tooltip title={`Formula ${record.no_formula || ''}; dihitung dari biaya total BOM aktif dibagi Qty Build, lalu dikalikan Qty penjualan. Tidak mengubah HPP atau Laba/Rugi.`}>
          {formatCurrency(value)}
        </Tooltip>
      ),
    },
    {
      title: 'Biaya Pengeluaran (SPM/FIFO)',
      dataIndex: 'biaya_pengeluaran_spm',
      key: 'biaya_pengeluaran_spm',
      width: 185,
      align: 'right',
      render: (value, record) => value == null ? '-' : (
        <Tooltip title={record.biaya_pengeluaran_sumber === 'FIFO'
          ? `SPM tidak tertaut. Nilai memakai transaksi FIFO ${record.reff_hpp || ''}; sudah termasuk dalam HPP dan tidak ditambahkan ulang.`
          : 'Rincian biaya bahan baku SPM yang dialokasikan ke transaksi ini. Sudah termasuk dalam HPP produksi bila HPP aktual tersedia; tidak ditambahkan ulang.'}>
          {formatCurrency(value)}
        </Tooltip>
      ),
    },
    {
      title: 'Laba/Rugi',
      dataIndex: 'laba_rugi',
      key: 'laba_rugi',
      width: 150,
      align: 'right',
      render: value => (
        <Text strong style={{ color: Number(value || 0) >= 0 ? '#00a92f' : '#d41452' }}>
          {formatCurrency(value)}
        </Text>
      ),
    },
    {
      title: '%',
      dataIndex: 'persen',
      key: 'persen',
      width: 95,
      align: 'right',
      filters: [
        { text: '<0%', value: 'negative' },
        { text: '>0%', value: 'positive' },
      ],
      filterMultiple: false,
      filteredValue: marginFilter ? [marginFilter] : null,
      render: value => (
        <Text strong style={{ color: Number(value || 0) >= 0 ? '#00a92f' : '#d41452' }}>
          {Number(value || 0).toLocaleString('id-ID', { maximumFractionDigits: 2 })}%
        </Text>
      ),
    },
    {
      title: 'Reff HPP',
      dataIndex: 'reff_hpp',
      key: 'reff_hpp',
      width: 170,
      ellipsis: { showTitle: false },
      render: (value, record) => {
        const details = record.fifo_details || []
        const tag = (
          <Tag
            color={String(value).startsWith('FIFO') ? 'gold' : 'cyan'}
            style={details.length ? { cursor: 'pointer' } : undefined}
          >
            {value || '-'}
          </Tag>
        )
        if (!value) return '-'
        if (!details.length) return <Tooltip title={value}>{tag}</Tooltip>
        return (
          <Popover
            title="Detail FIFO HPP"
            content={renderFifoDetails(details)}
            trigger="click"
            placement="leftTop"
          >
            {tag}
          </Popover>
        )
      },
    },
    {
      title: 'No SPK',
      dataIndex: 'no_spk',
      key: 'no_spk',
      width: 170,
      ellipsis: { showTitle: false },
      render: value => value ? <Tooltip title={value}><Tag color="processing">{value}</Tag></Tooltip> : '-',
    },
    {
      title: 'No Pengeluaran Material (SPM)',
      dataIndex: 'no_pengeluaran_spm',
      key: 'no_pengeluaran_spm',
      width: 230,
      ellipsis: { showTitle: false },
      render: value => value ? <Tooltip title={value}><Text code>{value}</Text></Tooltip> : '-',
    },
    {
      title: 'Remarks',
      dataIndex: 'remarks',
      key: 'remarks',
      width: 220,
      render: (value, record) => (
        <Input
          value={value}
          placeholder="Isi remarks..."
          onChange={event => handleRemarkChange(record.row_key, event.target.value)}
          onBlur={() => handleRemarkSave(record)}
          onPressEnter={event => event.currentTarget.blur()}
        />
      ),
    },
  ]

  const visibleColumns = filterColumnsByPermission('profit_loss', columns, user)
  const isProfit = Number(summary.laba_rugi || 0) >= 0

  return (
    <div style={{ maxWidth: 1440 }}>
      <div style={{ marginBottom: 16 }}>
        <Title level={3} style={{ marginBottom: 4 }}>Profit &amp; Loss</Title>
        <Text type="secondary">Biaya formula adalah estimasi berdasarkan BOM aktif per barang dan Qty Build; tidak mengubah HPP atau Laba/Rugi. Biaya pengeluaran memakai nilai SPM jika tertaut, atau nilai transaksi FIFO jika SPM tidak tertaut. Nilai tersebut sudah termasuk dalam HPP dan tidak ditambahkan ulang.</Text>
      </div>

      <Row gutter={[16, 16]} style={{ marginBottom: 16 }}>
        <Col xs={24} sm={12} lg={4}>
          <Card size="small">
            <Statistic title="Jumlah" value={formatCurrency(summary.total_jumlah)} valueStyle={{ color: '#00a92f' }} />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={4}>
          <Card size="small">
            <Statistic title="HPP" value={formatCurrency(summary.total_hpp)} valueStyle={{ color: '#ff7a00' }} />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={4}>
          <Card size="small">
            <Statistic title="Biaya Formula (Estimasi)" value={formatCurrency(summary.total_biaya_formula)} suffix={<Text type="secondary">{summary.rows_with_formula}/{summary.total_rows}</Text>} valueStyle={{ color: '#1677ff' }} />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={4}>
          <Card size="small">
            <Statistic title="Biaya Pengeluaran (SPM/FIFO)" value={formatCurrency(summary.total_biaya_pengeluaran_spm)} suffix={<Text type="secondary">{summary.rows_with_spm}/{summary.total_rows}</Text>} valueStyle={{ color: '#722ed1' }} />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={4}>
          <Card size="small">
            <Statistic
              title="Laba/Rugi"
              value={formatCurrency(summary.laba_rugi)}
              prefix={isProfit ? <ArrowUpOutlined /> : <ArrowDownOutlined />}
              valueStyle={{ color: isProfit ? '#00a92f' : '#d41452' }}
            />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={4}>
          <Card size="small">
            <Statistic title="Margin" value={summary.margin_pct} precision={2} suffix="%" valueStyle={{ color: isProfit ? '#11b7d8' : '#d41452' }} />
          </Card>
        </Col>
      </Row>

      <Card
        title={<span><FileSearchOutlined style={{ marginRight: 8, color: '#1a73e8' }} />Detail Profit &amp; Loss</span>}
        extra={
          <Space wrap>
            <RangePicker
              value={dateRange}
              format="DD/MM/YYYY"
              onChange={handleDate}
              placeholder={['Tgl Dari', 'Tgl Sampai']}
              style={{ width: 225 }}
            />
            <Search
              placeholder="Cari faktur, DO, SO, barang..."
              allowClear
              value={search}
              style={{ width: 280 }}
              prefix={<SearchOutlined />}
              onSearch={handleSearch}
              onChange={event => {
                setSearch(event.target.value)
                if (!event.target.value) handleSearch('')
              }}
            />
            <Select
              aria-label="Tahun ekspor bulanan"
              value={exportYear}
              onChange={setExportYear}
              style={{ width: 105 }}
              options={Array.from(
                { length: Math.max(dayjs().year() - 2023 + 1, 1) },
                (_, index) => 2023 + index,
              ).map(year => ({ value: year, label: String(year) }))}
            />
            <Select
              aria-label="Bulan ekspor bulanan"
              value={exportMonth}
              onChange={setExportMonth}
              style={{ width: 125 }}
              options={MONTH_OPTIONS}
            />
            <Button
              type="primary"
              icon={<FileExcelOutlined />}
              onClick={handleMonthlyExport}
              loading={exporting}
              style={{ background: '#217346', borderColor: '#217346' }}
            >
              Export Per Bulan
            </Button>
            <Button icon={<ReloadOutlined />} onClick={handleReset}>Reset</Button>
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
          rowKey={(row, index) => `${row.no_faktur}-${row.no_do}-${row.no_so}-${row.no_po}-${row.no_barang}-${index}`}
          columns={withTableSorters(visibleColumns)}
          dataSource={data}
          loading={loading}
          size="small"
          sticky
          scroll={{ x: 3040, y: 'calc(100vh - 360px)' }}
          rowClassName={record => Number(record.laba_rugi || 0) < 0 ? 'profit-loss-row-loss' : ''}
          onChange={handleTableChange}
          pagination={{
            ...pagination,
            showSizeChanger: true,
            pageSizeOptions: ['20', '50', '100'],
            showTotal: (total, range) => `${range[0]}-${range[1]} dari ${total} baris`,
          }}
        />
      </Card>

      <style>{`
        .profit-loss-row-loss td { background: #fff1f0 !important; }
      `}</style>
    </div>
  )
}
