from flask import Flask, render_template, jsonify, request
from flasgger import Swagger
from flask_socketio import SocketIO
from flask_cors import CORS
from flask_jwt_extended import (
    JWTManager, create_access_token, jwt_required,
    get_jwt_identity, get_jwt
)
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
import json
import hashlib
import io
import zipfile
import xml.etree.ElementTree as ET
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request as UrlRequest, urlopen
from werkzeug.middleware.proxy_fix import ProxyFix
from auth import (
    init_db, get_user, get_user_permissions,
    get_all_users, get_user_by_id, create_user, delete_user, verify_password,
    update_user_password, upsert_role, delete_role, get_all_column_permissions, get_user_column_permissions,
    save_barang_baru, get_barang_baru_log, get_max_logged_itemid,
    log_activity, get_audit_logs, connect_dashboard_db, DASHBOARD_DB_KIND
)
from integration_api import register_integration_api
try:
    import nats_publisher
except ImportError:
    nats_publisher = None
try:
    from delivery_order_consumer import (
        delivery_order_consumer,
        ensure_delivery_order_cost_table,
    )
except ImportError:
    delivery_order_consumer = None
    ensure_delivery_order_cost_table = None
import fdb
import logging
import os
import re
import threading
import time
import uuid
import zipfile


def load_env_file(path):
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env_file(Path(__file__).with_name(".env"))


def env_list(name, default="*"):
    value = os.getenv(name, default)
    values = [item.strip() for item in value.split(",") if item.strip()]
    return values or [default]


app = Flask(__name__)
SWAGGER_TEMPLATE = {
    "swagger": "2.0",
    "info": {
        "title": "Easy Dashboard API",
        "description": "Dokumentasi API Easy Dashboard",
        "version": "1.0.0",
    },
    "basePath": "/",
    "securityDefinitions": {
        "ApiKey": {
            "type": "apiKey",
            "name": "X-API-Key",
            "in": "header",
        },
        "Bearer": {
            "type": "apiKey",
            "name": "Authorization",
            "in": "header",
            "description": "JWT token format: Bearer <token>",
        },
    },
}
app.logger.setLevel(
    getattr(logging, os.getenv("EASY_LOG_LEVEL", "INFO").upper(), logging.INFO)
)
if os.getenv("EASY_TRUST_PROXY", "0").lower() in {"1", "true", "yes"}:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

CORS(app, resources={
    r"/api/integration/.*": {
        "origins": env_list(
            "EASY_INTEGRATION_CORS_ORIGINS",
            "https://calculator.gte.co.id",
        ),
        "allow_headers": ["Content-Type", "Authorization", "X-API-Key", "X-Request-ID"],
        "methods": ["GET", "OPTIONS"],
    },
    r"/api/.*": {
        "origins": env_list("EASY_DASHBOARD_CORS_ORIGINS", "*"),
    },
})
app.config["JWT_SECRET_KEY"] = os.getenv(
    "EASY_JWT_SECRET_KEY",
    "development-only-change-this-secret",
)
app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(hours=8)

jwt = JWTManager(app)
socketio = SocketIO(
    app,
    cors_allowed_origins=env_list("EASY_DASHBOARD_CORS_ORIGINS", "*"),
    max_http_buffer_size=50*1024*1024,
)

fbclient_path = os.getenv("EASY_FBCLIENT_PATH", "").strip()
if not fbclient_path:
    if os.name == "nt":
        fbclient_path = "C:/Program Files/Firebird/Firebird_3_0/fbclient.dll"
    else:
        candidates = (
            "/usr/local/lib/libfbclient.so.2",
            "/usr/lib/x86_64-linux-gnu/libfbclient.so.2",
            "/usr/lib/aarch64-linux-gnu/libfbclient.so.2",
            "/usr/lib/libfbclient.so.2",
        )
        fbclient_path = next((path for path in candidates if Path(path).exists()), candidates[0])
fdb.load_api(fbclient_path)

register_integration_api(app)


@app.route("/health")
def health():
    """
    Health check endpoint.
    ---
    tags:
      - System
    responses:
      200:
        description: Backend aktif
        schema:
          type: object
          properties:
            status:
              type: string
              example: ok
    """
    return jsonify({"status": "ok"})

if len(app.config["JWT_SECRET_KEY"]) < 32:
    app.logger.warning(
        "EASY_JWT_SECRET_KEY belum aman; gunakan secret acak minimal 32 karakter."
    )
if not any(
    len(key.strip()) >= 32
    for key in os.getenv("EASY_INTEGRATION_API_KEYS", "").split(",")
):
    app.logger.warning(
        "Integration API nonaktif: EASY_INTEGRATION_API_KEYS belum valid."
    )

# DB_CONFIG = {
#     "host": os.getenv("EASY_DB_HOST", "127.0.0.1"),
#     "port": int(os.getenv("EASY_DB_PORT", "3999")),
#     "database": os.getenv("EASY_DB_PATH", "D:/EASY/GTE.EASY6"),
#     "user": os.getenv("EASY_DB_USER", "SYSDBA"),
#     "password": os.getenv("EASY_DB_PASSWORD", "NewPassword123")
# }

DB_CONFIG = {
    "host": os.getenv("EASY_DB_HOST", "192.168.10.5"),
    "port": int(os.getenv("EASY_DB_PORT", "3999")),
    "database": os.getenv("EASY_DB_PATH", "E:/EASY/GTE.EASY6"),
    "user": os.getenv("EASY_DB_USER", "SYSDBA"),
    "password": os.getenv("EASY_DB_PASSWORD", "NewPassword123")
}

BACKEND_PORT = int(os.getenv("EASY_BACKEND_PORT", "5001"))
BACKGROUND_SYNC_ENABLED = os.getenv("EASY_BACKGROUND_SYNC_ENABLED", "0").lower() in {"1", "true", "yes"}
BACKGROUND_SYNC_INTERVAL = max(int(os.getenv("EASY_BACKGROUND_SYNC_INTERVAL", "60")), 10)

NATS_ENABLED = os.getenv("NATS_ENABLED", "0").lower() in {"1", "true", "yes"}
NATS_DELIVERY_COST_ENABLED = os.getenv("NATS_DELIVERY_COST_ENABLED", "0").lower() in {"1", "true", "yes"}
NATS_STOCK_SUBJECT = os.getenv("NATS_STOCK_SUBJECT", "stock.material.sync")
NATS_PRODUCTION_SUBJECT = os.getenv("NATS_PRODUCTION_SUBJECT", "production.spk.summary")
NATS_SYNC_INTERVAL = max(int(os.getenv("NATS_SYNC_INTERVAL", "60")), 10)
NATS_LIMIT = max(int(os.getenv("NATS_LIMIT", "1000")), 1)
NATS_CHUNK_SIZE = max(int(os.getenv("NATS_CHUNK_SIZE", "100")), 1)
NATS_PRODUCTION_LIMIT = min(max(int(os.getenv("NATS_PRODUCTION_LIMIT", "100")), 1), 100)


def configure_swagger(app):
    paths = {}
    converter_types = {
        "int": "integer",
        "float": "number",
        "path": "string",
        "string": "string",
    }

    try:
        from integration_api import ALLOWED_PARAMS, COMMON_PARAMS
    except ImportError:
        ALLOWED_PARAMS, COMMON_PARAMS = {}, set()

    for rule in app.url_map.iter_rules():
        if rule.endpoint.startswith(("static", "flasgger.")):
            continue

        path = re.sub(r"<(?:(\w+):)?(\w+)>", r"{\2}", rule.rule)
        methods = sorted(rule.methods - {"HEAD", "OPTIONS"})
        if not methods:
            continue

        tag = "Integration" if path.startswith("/api/integration/") else "API"
        if path == "/health":
            tag = "System"

        security = []
        if path.startswith("/api/integration/"):
            security = [{"ApiKey": []}]
        elif path.startswith("/api/"):
            security = [{"Bearer": []}]

        parameters = []
        for argument in sorted(rule.arguments):
            converter = rule._converters.get(argument)
            converter_name = converter.__class__.__name__.replace("Converter", "").lower() if converter else "string"
            parameters.append({
                "name": argument,
                "in": "path",
                "required": True,
                "type": converter_types.get(converter_name, "string"),
            })

        # Inject query params for integration_api
        if path.startswith("/api/integration/v1/"):
            resource = path.split("/api/integration/v1/")[-1].split("/")[0]
            allowed = ALLOWED_PARAMS.get(resource, set()) | COMMON_PARAMS
            for q_param in sorted(allowed):
                param_type = "integer" if q_param in {"limit", "offset", "page", "skip_count"} else "string"
                parameters.append({
                    "name": q_param,
                    "in": "query",
                    "required": False,
                    "type": param_type,
                })

        operations = {
            method.lower(): {
                "tags": [tag],
                "summary": rule.endpoint,
                "parameters": parameters,
                "security": security,
                "responses": {
                    "200": {"description": "Success"},
                    "400": {"description": "Bad request"},
                    "401": {"description": "Unauthorized"},
                    "500": {"description": "Server error"},
                },
            }
            for method in methods
        }
        paths.setdefault(path, {}).update(operations)

    Swagger(app, template={**SWAGGER_TEMPLATE, "paths": paths})


def connect_easy_db(retries=2, delay=0.4):
    last_error = None
    for attempt in range(retries + 1):
        try:
            return fdb.connect(**DB_CONFIG)
        except Exception as exc:
            last_error = exc
            app.logger.warning(
                "EASY DB connect failed attempt %s/%s to %s:%s %s: %s",
                attempt + 1,
                retries + 1,
                DB_CONFIG.get("host"),
                DB_CONFIG.get("port"),
                DB_CONFIG.get("database"),
                exc,
            )
            if attempt < retries:
                time.sleep(delay)
    raise last_error

MODULE_COLUMNS = {
    "stock": [
        "itemno", "description", "description2", "quantity", "minimum_qty", "unit", "category",
        "cost_description", "stock_note", "code_product",
    ],
    "gudang": [
        "warehouse_id", "name", "description", "address", "pic", "branch_code",
        "status", "total_items", "total_qty", "warehouse_name", "itemno",
        "description2", "unit", "category", "quantity", "total_quantity",
        "code_product", "item_type", "inventory_type", "suspended", "warehouse_quantities",
    ],
    "siinas": [
        "tanggal_gp", "kode_kategori", "nilai_produksi_gp",
        "kts_satuan_asli", "kts_standar_kgm",
        "nilai_produksi_kgm", "nilai_produksi_asli",
    ],
    "barang-baru": [
        "created_at", "itemno", "description", "description2", "unit",
    ],
    "riwayat": [
        "txdate", "itemno", "description", "txtype", "quantity", "unit", "keterangan",
    ],
    "permintaan": [
        "no_permintaan", "tgl_permintaan", "deskripsi_pr", "status_pr", "no_barang", "deskripsi_barang",
        "qty", "unit", "no_po", "tgl_po", "qty_po", "unit_po", "vendor",
        "harga_satuan", "total_pesanan", "status_po", "target_diterima",
        "tgl_diterima", "no_bpb", "negara_pemasok", "kurs", "akun_persediaan",
        "deskripsi",
    ],
    "pembelian": [
        "no_pembelian", "tgl_pembelian", "tgl_ekspetasi",
        "no_permintaan", "tgl_permintaan", "no_pemasok", "nama_pemasok",
        "deskripsi", "no_barang", "deskripsi_barang", "qty", "uom",
        "price", "disc_pct", "ppn_kode", "ppn_rate", "ppn_amount", "amount",
    ],
    "pemasok": [
        "id", "no_pemasok", "nama_pemasok", "alamat_1", "alamat_2",
        "kota", "provinsi", "kode_pos", "negara", "kontak", "telp",
        "fax", "email", "website", "saldo", "credit_limit", "mata_uang",
        "catatan", "dihentikan",
    ],
    "penerimaan": [
        "no_penerimaan", "no_formulir", "tgl_penerimaan", "no_pemasok", "nama_pemasok",
        "deskripsi", "no_barang", "deskripsi_barang", "qty", "unit", "harga",
        "no_pesanan", "no_permintaan",
    ],
    "fpb": [
        "no_faktur", "no_faktur_dp", "tgl_faktur_dp", "tgl_faktur", "no_pemasok",
        "nama_pemasok", "nilai_faktur", "uang_muka", "nilai_terbayar", "terhutang",
        "jatuh_tempo", "deskripsi", "no_po", "status", "overdue",
    ],
    "penjualan_so": [
        "no_so", "tgl_so", "tgl_estimasi", "under", "no_pelanggan", "nama_pelanggan",
        "no_po_customer", "no_qtn", "nama_salesman", "no_barang", "code_product", "deskripsi_barang", "qty",
        "qty_shipped", "sisa_kirim", "stok_tersedia", "uom", "unit_price", "disc_pct",
        "ppn_rate", "ppn_amount", "subtotal", "amount", "no_pengiriman",
        "tgl_pengiriman", "no_spk", "tgl_spk", "estimasi_spk", "material_progress",
        "total_mat_plan", "total_mat_keluar", "status", "shipto", "deskripsi_so",
    ],
    "penjualan": [
        "no_penjualan", "tgl_penjualan", "no_pelanggan", "nama_pelanggan", "no_po",
        "deskripsi", "no_barang", "deskripsi_barang", "qty", "uom", "price",
        "disc_pct", "ppn_kode", "ppn_rate", "ppn_amount", "amount",
    ],
    "penjualan_do": [
        "no_pengiriman", "tgl_pengiriman", "no_pelanggan", "nama_pelanggan", "no_po",
        "no_pesanan", "tgl_pesanan", "deskripsi", "no_barang", "deskripsi_barang",
        "qty", "uom", "no_do", "tanggal", "nilai_faktur", "status",
    ],
    "invoice": [
        "no_faktur", "tgl_faktur", "no_po", "no_pesanan", "no_pengiriman",
        "no_pelanggan", "nama_pelanggan", "nilai_faktur", "uang_muka",
        "nilai_terbayar", "terhutang", "umur_hari", "umur_label", "umur_color",
        "deskripsi",
    ],
    "spk": [
        "no_spk", "tanggal", "estimasi", "tgl_selesai", "deskripsi", "no_barang",
        "nama_barang", "job_desc", "qty", "uom", "status_barang", "tipe_persediaan",
        "no_pesanan", "no_po", "keterangan", "qty_konversi", "total_mat_plan", "total_mat_keluar",
        "material_progress", "production_status",
    ],
    "formula": [
        "formula_id", "no_formula", "kategori_produk", "deskripsi_formula",
        "no_barang", "spesifikasi_produk", "qty_build", "unit", "status",
        "status_code", "total_material",
    ],
    "biaya_produksi": [
        "no_biaya_produksi", "deskripsi", "biaya_per_jam", "no_akun",
        "nama_akun", "status", "status_code",
    ],
    "standarisasi_harga": [
        "standar_id", "no_standarisasi", "deskripsi", "tanggal_mulai",
        "tanggal_standarisasi", "template", "status", "status_code",
        "total_barang",
    ],
    "fifo": [
        "no_barang", "deskripsi_barang", "kategori_barang",
        "satuan_1", "stok_satuan_1", "satuan_2", "stok_satuan_2",
        "satuan_3", "stok_satuan_3", "harga_fifo", "nilai_stock",
        "sumber_harga",
    ],
    "monitoring_formula": [
        "wodet_id", "no_spk", "tanggal", "product_code", "code_product", "no_barang", "nama_barang", "qty_spk",
        "uom", "spk_note", "no_job", "no_formula", "formula_material_count", "spk_material_count",
        "spm_material_count", "formula_vs_spk_status", "spk_vs_spm_status",
        "no_spm", "tgl_spm",
        "material_stock_status", "material_stock_shortage_count",
        "formula_material_cost", "formula_production_cost", "formula_total_cost",
        "spm_material_cost",
        "spk_material_cost", "spk_production_cost", "spk_total_cost",
        "hpp_total_actual", "hpp_per_unit", "hpp_per_unit_spk", "hpp_status",
        "material_cost_diff", "production_cost_diff", "total_cost_diff",
        "no_pesanan", "no_po", "sales_unit_price", "sales_total", "sales_price_source",
        "wip_reconciliation", "remarks",
    ],
    "spm": [
        "no_pengeluaran", "tgl_pengeluaran", "no_pk", "tgl_pk", "deskripsi",
        "no_barang", "deskripsi_barang", "qty_keluar", "qty_plan", "satuan",
        "persentase", "status",
    ],
    "gp": [
        "no_hasil", "tgl_hasil", "no_spk", "no_spm", "deskripsi", "no_barang",
        "deskripsi_barang", "qty_jadi", "qty_plan", "uom", "persentase", "status",
    ],
    "hpp": [
        "no_barang", "deskripsi_barang", "qty_produksi", "qty_terjual",
        "hpp_total", "hpp_per_unit", "harga_jual_rata", "nilai_jual",
        "laba_rugi", "margin_pct", "status", "sales_details",
    ],
    "profit_loss": [
        "customer", "no_faktur", "no_do", "no_so", "no_po", "tgl_faktur",
        "no_barang", "code_product", "deskripsi_barang", "qty", "satuan", "harga_satuan", "jumlah", "hpp", "biaya_formula", "no_formula", "biaya_pengeluaran_spm", "laba_rugi",
        "persen", "reff_hpp", "no_spk", "no_pengeluaran_spm", "remarks", "fifo_details",
    ],
    "aset": [
        "no_aktiva", "nama_aktiva", "tanggal_aktiva", "nilai_aktiva",
        "deskripsi",
    ],
    "aset_bangunan": [
        "tanggal", "no_project", "nama_project", "no_akun", "nama_akun",
        "no_dokumen", "deskripsi", "nilai",
    ],
    "beban_gaji": [
        "tanggal", "no_akun", "nama_akun", "sumber", "tipe_transaksi",
        "no_dokumen", "deskripsi", "nilai",
    ],
    "beban_etoll": [
        "tanggal", "no_akun", "nama_akun", "sumber", "tipe_transaksi",
        "no_dokumen", "deskripsi", "nilai",
    ],
    "beban_transport": [
        "tanggal", "no_akun", "nama_akun", "sumber", "tipe_transaksi",
        "no_dokumen", "deskripsi", "nilai",
    ],
    "beban_utilitas": [
        "tanggal", "no_akun", "nama_akun", "sumber", "tipe_transaksi",
        "no_dokumen", "deskripsi", "nilai",
    ],
}

MODULE_COLUMN_PARENTS = {
    "stock": "stock",
    "gudang": "stock",
    "siinas": "siinas",
    "barang-baru": "barang-baru",
    "riwayat": "riwayat",
    "permintaan": "pembelian",
    "pembelian": "pembelian",
    "pemasok": "pembelian",
    "penerimaan": "pembelian",
    "fpb": "pembelian",
    "penjualan_so": "penjualan",
    "penjualan": "penjualan",
    "penjualan_do": "penjualan",
    "invoice": "penjualan",
    "spk": "spk",
    "formula": "spk",
    "biaya_produksi": "spk",
    "standarisasi_harga": "spk",
    "fifo": "spk",
    "monitoring_formula": "spk",
    "spm": "spk",
    "gp": "spk",
    "hpp": "akuntansi",
    "profit_loss": "akuntansi",
    "aset": "akuntansi",
    "aset_bangunan": "akuntansi",
    "beban_gaji": "akuntansi",
    "beban_etoll": "akuntansi",
    "beban_transport": "akuntansi",
    "beban_utilitas": "akuntansi",
}

MODULE_REQUIRED_RESPONSE_KEYS = {
    "stock": ["itemno"],
    "gudang": ["warehouse_id", "name"],
    "siinas": ["no_barang"],
    "barang-baru": ["itemno"],
    "riwayat": ["itemno"],
    "permintaan": ["no_permintaan", "no_barang"],
    "pembelian": ["no_pembelian", "no_barang"],
    "pemasok": ["id", "no_pemasok", "nama_pemasok", "dihentikan"],
    "penerimaan": ["no_penerimaan", "no_barang"],
    "fpb": ["no_faktur"],
    "penjualan_so": ["no_so", "no_barang", "code_product", "no_spk", "tgl_spk"],
    "penjualan": ["no_penjualan", "no_barang"],
    "penjualan_do": ["no_pengiriman", "no_barang"],
    "invoice": ["no_faktur"],
    "spk": ["wodet_id", "no_spk", "no_barang"],
    "formula": ["formula_id", "no_formula", "no_barang"],
    "biaya_produksi": ["no_biaya_produksi"],
    "standarisasi_harga": ["standar_id", "no_standarisasi"],
    "fifo": ["no_barang"],
    "monitoring_formula": [
        "wodet_id", "no_spk", "no_barang", "product_code", "materials", "production_details",
        "gp_id", "gp_detail_id", "no_gp", "tgl_gp", "tgl_spk", "qty_gp", "deskripsi_gp",
        "spk_note", "no_job",
        "tgl_selesai", "qty_hasil_produksi", "production_progress", "production_results",
        "tgl_qc", "status_qc", "progress_qc",
        "no_faktur", "tgl_faktur",
        "qty_berhenti_produksi",
        "total_mat_plan", "total_mat_keluar", "material_progress", "production_status",
        "hpp_total_actual", "hpp_per_unit", "hpp_per_unit_spk", "hpp_status",
        "wip_reconciliation", "remarks",
    ],
    "spm": ["no_pengeluaran", "no_barang"],
    "gp": ["no_hasil", "no_barang"],
    "hpp": ["no_barang", "sales_details"],
    "profit_loss": ["row_key", "customer", "no_faktur", "no_do", "no_so", "no_po", "no_barang", "code_product", "deskripsi_barang", "no_pengeluaran_spm", "fifo_details", "biaya_pengeluaran_sumber"],
    "aset": ["no_aktiva"],
    "aset_bangunan": ["tanggal", "no_project", "nilai"],
    "beban_gaji": ["tanggal", "nilai"],
    "beban_etoll": ["tanggal", "nilai"],
    "beban_transport": ["tanggal", "nilai"],
    "beban_utilitas": ["tanggal", "nilai"],
}

def filter_record_columns(module, rows, user=None):
    user = user or get_current_user()
    if user.get("role") == "admin":
        return rows
    allowed = get_user_column_permissions(user.get("role")).get(module)
    if not allowed:
        return rows
    allowed_set = set(allowed) | set(MODULE_REQUIRED_RESPONSE_KEYS.get(module, []))
    if module == "penjualan_so" and "no_po_customer" in allowed_set:
        allowed_set.add("no_qtn")
    if module == "gudang" and "warehouse_quantities" in allowed_set:
        return [
            {
                key: value
                for key, value in row.items()
                if key in allowed_set or str(key).startswith("qty_")
            }
            for row in rows
        ]
    return [{key: value for key, value in row.items() if key in allowed_set} for row in rows]

# ─── HELPER ──────────────────────────────────────────────────────────────────

@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json()
    username = data.get("username", "")
    password = data.get("password", "")
    user = get_user(username)
    if not user or not verify_password(password, user["password"]):
        log_activity(
            username=username,
            action="login_failed",
            module="auth",
            description=f"Login gagal untuk username {username}",
            ip_address=get_request_ip(),
            user_agent=request.headers.get("User-Agent"),
        )
        return jsonify({"message": "Username atau password salah"}), 401
    permissions = get_user_permissions(user["role"])
    column_permissions = get_user_column_permissions(user["role"])
    additional_claims = {
        "id": user["id"], "name": user["name"],
        "role": user["role"], "permissions": permissions
    }
    token = create_access_token(identity=user["username"], additional_claims=additional_claims)
    log_activity(
        username=user["username"],
        name=user["name"],
        role=user["role"],
        action="login",
        module="auth",
        description=f"{user['name']} login ke aplikasi",
        ip_address=get_request_ip(),
        user_agent=request.headers.get("User-Agent"),
    )
    return jsonify({
        "token": token,
        "user": {
            "id": user["id"], "username": user["username"],
            "name": user["name"], "role": user["role"],
            "permissions": permissions,
            "column_permissions": column_permissions,
        }
    })

@app.route("/api/me")
@jwt_required()
def me():
    username = get_jwt_identity()
    claims = get_jwt()
    role = claims.get("role")
    return jsonify({
        "username": username, "id": claims.get("id"),
        "name": claims.get("name"), "role": role,
        "permissions": get_user_permissions(role),
        "column_permissions": get_user_column_permissions(role),
    })

def get_current_user():
    username = get_jwt_identity()
    claims = get_jwt()
    role = claims.get("role")
    return {
        "username": username, "id": claims.get("id"),
        "name": claims.get("name"), "role": role,
        "permissions": get_user_permissions(role),
        "column_permissions": get_user_column_permissions(role),
    }

def check_permission(required_module):
    user = get_current_user()
    if user["role"] == "admin":
        return True
    return required_module in user.get("permissions", [])

def get_request_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr

def audit_current_user(action, module=None, description=None, metadata=None):
    user = get_current_user()
    log_activity(
        username=user.get("username"),
        name=user.get("name"),
        role=user.get("role"),
        action=action,
        module=module,
        description=description,
        metadata=metadata,
        ip_address=get_request_ip(),
        user_agent=request.headers.get("User-Agent"),
    )


# ─── USER MANAGEMENT ─────────────────────────────────────────────────────────

@app.route("/api/users", methods=["GET"])
@jwt_required()
def list_users():
    identity = get_current_user()
    if identity["role"] != "admin":
        return jsonify({"message": "Akses ditolak"}), 403
    return jsonify(get_all_users())

@app.route("/api/users", methods=["POST"])
@jwt_required()
def add_user():
    identity = get_current_user()
    if identity["role"] != "admin":
        return jsonify({"message": "Akses ditolak"}), 403
    data = request.get_json()
    ok, msg = create_user(data.get("username"), data.get("password"), data.get("name"), data.get("role"))
    if ok:
        audit_current_user(
            "create_user",
            "users",
            f"Menambahkan user {data.get('username')} ({data.get('name')})",
            {"target_username": data.get("username"), "target_name": data.get("name"), "target_role": data.get("role")},
        )
    return jsonify({"message": msg}), 200 if ok else 400

@app.route("/api/users/<int:user_id>", methods=["DELETE"])
@jwt_required()
def remove_user(user_id):
    identity = get_current_user()
    if identity["role"] != "admin":
        return jsonify({"message": "Akses ditolak"}), 403
    target_user = get_user_by_id(user_id)
    deleted = delete_user(user_id)
    if target_user and deleted:
        audit_current_user(
            "delete_user",
            "users",
            f"Menghapus user {target_user.get('username')} ({target_user.get('name')})",
            {"target_user_id": user_id, "target_username": target_user.get("username"), "target_role": target_user.get("role")},
        )
    if not deleted:
        return jsonify({"message": "User tidak dapat dihapus"}), 400
    return jsonify({"message": "User dihapus"})

@app.route("/api/users/<int:user_id>/password", methods=["PATCH"])
@jwt_required()
def change_user_password(user_id):
    identity = get_current_user()
    if identity["role"] != "admin":
        return jsonify({"message": "Akses ditolak"}), 403

    data = request.get_json() or {}
    password = data.get("password", "")
    target_user = get_user_by_id(user_id)
    ok, msg = update_user_password(user_id, password)
    if ok and target_user:
        audit_current_user(
            "change_password",
            "users",
            f"Mengganti password user {target_user.get('username')} ({target_user.get('name')})",
            {"target_user_id": user_id, "target_username": target_user.get("username"), "target_role": target_user.get("role")},
        )
    return jsonify({"message": msg}), 200 if ok else 400

@app.route("/api/audit/event", methods=["POST"])
@jwt_required()
def audit_event():
    data = request.get_json() or {}
    audit_current_user(
        data.get("action", "activity"),
        data.get("module"),
        data.get("description"),
        data.get("metadata"),
    )
    return jsonify({"message": "Aktivitas dicatat"})

@app.route("/api/audit-logs")
@jwt_required()
def api_audit_logs():
    identity = get_current_user()
    if identity["role"] != "admin":
        return jsonify({"message": "Akses ditolak"}), 403
    result = get_audit_logs(
        search=request.args.get("search", ""),
        action=request.args.get("action", ""),
        module=request.args.get("module", ""),
        date_from=request.args.get("date_from") or None,
        date_to=request.args.get("date_to") or None,
        limit=int(request.args.get("limit", 100)),
        offset=int(request.args.get("offset", 0)),
    )
    return jsonify(result)

@app.route("/api/roles", methods=["GET"])
@jwt_required()
def list_roles():
    identity = get_current_user()
    if identity["role"] != "admin":
        return jsonify({"message": "Akses ditolak"}), 403
    from auth import get_all_roles
    return jsonify(get_all_roles())

@app.route("/api/column-permissions", methods=["GET"])
@jwt_required()
def list_column_permissions():
    identity = get_current_user()
    if identity["role"] != "admin":
        return jsonify({"message": "Akses ditolak"}), 403
    return jsonify({
        "available": MODULE_COLUMNS,
        "parents": MODULE_COLUMN_PARENTS,
        "permissions": get_all_column_permissions(),
    })

@app.route("/api/roles", methods=["POST"])
@jwt_required()
def save_role():
    identity = get_current_user()
    if identity["role"] != "admin":
        return jsonify({"message": "Akses ditolak"}), 403

    data = request.get_json() or {}
    role = data.get("role", "")
    modules = data.get("modules", [])
    column_permissions = data.get("column_permissions", None)
    ok, msg = upsert_role(role, modules, column_permissions)
    if ok:
        audit_current_user(
            "save_role",
            "users",
            f"Menyimpan role {role}",
            {"target_role": role, "modules": modules, "column_permissions": column_permissions},
        )
    return jsonify({"message": msg}), 200 if ok else 400

@app.route("/api/roles/<role>", methods=["DELETE"])
@jwt_required()
def remove_role(role):
    identity = get_current_user()
    if identity["role"] != "admin":
        return jsonify({"message": "Akses ditolak"}), 403

    ok, msg = delete_role(role)
    if ok:
        audit_current_user(
            "delete_role",
            "users",
            f"Menghapus role {role}",
            {"target_role": role},
        )
    return jsonify({"message": msg}), 200 if ok else 400


# ─── STOCK ───────────────────────────────────────────────────────────────────

def _split_filter_values(value):
    if not value:
        return []
    return [item for item in str(value).split("||") if item]


def _first_filter_text(filters, key):
    values = filters.get(key) or []
    return str(values[0] or "").strip() if values else ""


STOCK_CODE_PRODUCT_CANDIDATES = (
    "ITEMRESERVED1", "RESERVED1", "USERFIELD1", "CUSTOMFIELD1",
    "CODEPRODUCT", "CODE_PRODUCT",
)


def _split_code_product_tokens(value):
    tokens = []
    seen = set()
    for token in str(value or "").replace(";", ",").split(","):
        clean = token.strip().upper()
        if clean and clean not in seen:
            seen.add(clean)
            tokens.append(clean)
    return tokens


def _normalize_stock_code_search(value):
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


def _stock_normalized_code_expr(column_expr):
    normalized = f"UPPER(COALESCE({column_expr}, ''))"
    for char in ("-", ".", " ", "/", "_"):
        normalized = f"REPLACE({normalized}, '{char}', '')"
    return normalized


def _stock_code_product_expr(cur):
    columns = set(_get_table_columns(cur, "ITEM"))
    column = _match_column(columns, STOCK_CODE_PRODUCT_CANDIDATES)
    return f"i.{column}" if column else "CAST('' AS VARCHAR(255))"


def _easy_stock_expr(item_expr="i.ITEMNO", through_today=False):
    item_expr = item_expr or "i.ITEMNO"
    saldo_expr = f"""
        COALESCE((
            SELECT SUM(sw.QTY)
            FROM SALDO_WHS sw
            WHERE sw.ITEMNO = {item_expr}
        ), 0)
    """
    if not through_today:
        return f"({saldo_expr})"
    return f"""
        (
            {saldo_expr}
            - COALESCE((
                SELECT SUM(h.QUANTITY)
                FROM ITEMHIST h
                WHERE h.ITEMNO = {item_expr}
                  AND h.TXDATE > CURRENT_DATE
            ), 0)
        )
    """


def _warehouse_stock_expr(warehouse_id, item_expr="i.ITEMNO", through_today=False):
    warehouse_id = int(warehouse_id)
    item_expr = item_expr or "i.ITEMNO"
    saldo_expr = f"""
        COALESCE((
            SELECT SUM(sw.QTY)
            FROM SALDO_WHS sw
            WHERE sw.WAREHOUSEID = {warehouse_id}
              AND sw.ITEMNO = {item_expr}
        ), 0)
    """
    if not through_today:
        return f"({saldo_expr})"
    return f"""
        (
            {saldo_expr}
            - COALESCE((
                SELECT SUM(h.QUANTITY)
                FROM ITEMHIST h
                WHERE h.WAREHOUSEID = {warehouse_id}
                  AND h.ITEMNO = {item_expr}
                  AND h.TXDATE > CURRENT_DATE
            ), 0)
            - COALESCE((
                SELECT SUM(
                    CASE
                        WHEN wt.TOWHID = {warehouse_id} THEN wd.QUANTITY
                        WHEN wt.FROMWHID = {warehouse_id} THEN -wd.QUANTITY
                        ELSE 0
                    END
                )
                FROM WTRANDET wd
                JOIN WTRAN wt ON wt.TRANSFERID = wd.TRANSFERID
                WHERE wd.ITEMNO = {item_expr}
                  AND (wt.TOWHID = {warehouse_id} OR wt.FROMWHID = {warehouse_id})
                  AND wt.TRANSFERDATE > CURRENT_DATE
            ), 0)
        )
    """


def _stock_code_product_filter_clause(filters, code_product_expr):
    code_values = (filters or {}).get("code_product") or []
    code_tokens = []
    for value in code_values:
        if value == "__EMPTY__":
            continue
        code_tokens.extend(_split_code_product_tokens(value))

    conditions = []
    params = []
    if code_tokens:
        normalized_expr = f"(',' || REPLACE(UPPER(COALESCE({code_product_expr}, '')), ' ', '') || ',')"
        token_conditions = []
        for token in code_tokens:
            token_conditions.append(f"{normalized_expr} CONTAINING ?")
            params.append(f",{token.replace(' ', '')},")
        conditions.append(f"({' OR '.join(token_conditions)})")
    if "__EMPTY__" in code_values:
        conditions.append(f"COALESCE(TRIM({code_product_expr}), '') = ''")

    return conditions, params


def _stock_where_clause(search="", filters=None, code_product_expr="CAST('' AS VARCHAR(255))"):
    filters = filters or {}
    conditions = []
    if not search:
        conditions.extend([
            "COALESCE(i.ITEMTYPE, 0) = 0",
            "COALESCE(i.SUSPENDED, 0) = 0",
            "COALESCE(UPPER(TRIM(c.NAME)), '') NOT IN ('CF', 'MF')",
        ])
    else:
        conditions.append("i.ITEMNO IS NOT NULL")
    params = []
    stock_qty_expr = _easy_stock_expr("i.ITEMNO")

    if search:
        normalized_search = _normalize_stock_code_search(search)
        normalized_itemno_expr = _stock_normalized_code_expr("i.ITEMNO")
        normalized_code_product_expr = _stock_normalized_code_expr(code_product_expr)
        search_parts = [f"""(
            LOWER(i.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
            OR LOWER(i.ITEMDESCRIPTION2) CONTAINING LOWER(?)
            OR LOWER({code_product_expr}) CONTAINING LOWER(?)
            OR {normalized_itemno_expr} CONTAINING ?
            OR {normalized_code_product_expr} CONTAINING ?
            OR LOWER(i.UNIT1) CONTAINING LOWER(?)
            OR LOWER(COALESCE(c.NAME, '')) CONTAINING LOWER(?)
            OR CAST(COALESCE(i.MINIMUMQTY, 0) AS VARCHAR(50)) CONTAINING ?
            OR CAST({stock_qty_expr} AS VARCHAR(50)) CONTAINING ?
            OR (? CONTAINING 'stok' AND COALESCE(i.MINIMUMQTY, 0) > 0 AND {stock_qty_expr} < COALESCE(i.MINIMUMQTY, 0))
            OR (? CONTAINING 'fifo' AND NOT EXISTS (
                SELECT 1
                FROM STANDARBIAYABRGDET sd
                WHERE sd.ITEMNO = i.ITEMNO
                  AND COALESCE(sd.NEWCOST, 0) > 0
            ) AND EXISTS (
                SELECT 1
                FROM ITEMHIST ih
                WHERE ih.ITEMNO = i.ITEMNO
                  AND COALESCE(ih.COST, 0) > 0
            ))
            OR (? CONTAINING 'standarisasi' AND EXISTS (
                SELECT 1
                FROM STANDARBIAYABRGDET sd
                WHERE sd.ITEMNO = i.ITEMNO
                  AND COALESCE(sd.NEWCOST, 0) > 0
            ))
            OR EXISTS (
                SELECT 1
                FROM STANDARBIAYABRGDET sd
                WHERE sd.ITEMNO = i.ITEMNO
                  AND COALESCE(sd.NEWCOST, 0) > 0
                  AND LOWER(sd.NOSTANDARBRG) CONTAINING LOWER(?)
            )
        )"""]
        params.extend([
            search, search, search, search,
            normalized_search, normalized_search,
            search, search, search, search,
            search.lower(), search.lower(), search.lower(), search,
        ])

        search_tokens = [
            token for token in "".join(ch if ch.isalnum() else " " for ch in str(search)).split()
            if len(token) >= 2
        ]
        if len(search_tokens) >= 2:
            token_fields = " || ' ' || ".join([
                "COALESCE(i.ITEMNO, '')",
                "COALESCE(i.ITEMDESCRIPTION, '')",
                "COALESCE(i.ITEMDESCRIPTION2, '')",
                f"COALESCE({code_product_expr}, '')",
            ])
            token_conditions = []
            for token in search_tokens:
                token_conditions.append(f"LOWER({token_fields}) CONTAINING LOWER(?)")
                params.append(token)
            search_parts.append(f"({' AND '.join(token_conditions)})")
        conditions.append(f"({' OR '.join(search_parts)})")

    text_filter_map = {
        "itemno": "i.ITEMNO",
        "description": "i.ITEMDESCRIPTION",
        "description2": "i.ITEMDESCRIPTION2",
        "code_product": code_product_expr,
        "unit": "i.UNIT1",
    }
    for filter_key, column_expr in text_filter_map.items():
        if filter_key == "code_product":
            continue
        filter_text = _first_filter_text(filters, filter_key)
        if filter_text:
            conditions.append(f"LOWER({column_expr}) CONTAINING LOWER(?)")
            params.append(filter_text)

    code_conditions, code_params = _stock_code_product_filter_clause(filters, code_product_expr)
    conditions.extend(code_conditions)
    params.extend(code_params)

    quantity_text = _first_filter_text(filters, "quantity")
    if quantity_text:
        conditions.append(f"CAST({stock_qty_expr} AS VARCHAR(50)) CONTAINING ?")
        params.append(quantity_text)

    minimum_values = filters.get("minimum_qty") or []
    if minimum_values:
        conditions.append("CAST(COALESCE(i.MINIMUMQTY, 0) AS VARCHAR(50)) CONTAINING ?")
        params.append(str(minimum_values[0] or "").strip())

    note_values = filters.get("stock_note") or []
    if note_values:
        note_conditions = []
        if "Stok di bawah minimum" in note_values:
            note_conditions.append(f"(COALESCE(i.MINIMUMQTY, 0) > 0 AND {stock_qty_expr} < COALESCE(i.MINIMUMQTY, 0))")
        if "__EMPTY__" in note_values:
            note_conditions.append(f"NOT (COALESCE(i.MINIMUMQTY, 0) > 0 AND {stock_qty_expr} < COALESCE(i.MINIMUMQTY, 0))")
        if note_conditions:
            conditions.append(f"({' OR '.join(note_conditions)})")

    category_values = filters.get("category") or []
    if category_values:
        category_conditions = []
        normal_categories = [value for value in category_values if value != "__EMPTY__"]
        if normal_categories:
            category_conditions.append(f"COALESCE(c.NAME, '') IN ({_build_in_clause(normal_categories)})")
            params.extend(normal_categories)
        if "__EMPTY__" in category_values:
            category_conditions.append("COALESCE(c.NAME, '') = ''")
        if category_conditions:
            conditions.append(f"({' OR '.join(category_conditions)})")

    cost_values = filters.get("cost_description") or []
    if cost_values:
        cost_conditions = []
        stb_values = []
        for value in cost_values:
            if value == "__STANDARDIZED__":
                cost_conditions.append("""
                    EXISTS (
                        SELECT 1
                        FROM STANDARBIAYABRGDET sd
                        WHERE sd.ITEMNO = i.ITEMNO
                          AND COALESCE(sd.NEWCOST, 0) > 0
                    )
                """)
            elif value == "__UNSTANDARDIZED__":
                cost_conditions.append("""
                    NOT EXISTS (
                        SELECT 1
                        FROM STANDARBIAYABRGDET sd
                        WHERE sd.ITEMNO = i.ITEMNO
                          AND COALESCE(sd.NEWCOST, 0) > 0
                    )
                """)
            elif value == "HPP Metode FIFO":
                cost_conditions.append("""
                    NOT EXISTS (
                        SELECT 1
                        FROM STANDARBIAYABRGDET sd
                        WHERE sd.ITEMNO = i.ITEMNO
                          AND COALESCE(sd.NEWCOST, 0) > 0
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM ITEMHIST ih
                        WHERE ih.ITEMNO = i.ITEMNO
                          AND COALESCE(ih.COST, 0) > 0
                    )
                """)
            elif value == "__EMPTY__":
                cost_conditions.append("""
                    NOT EXISTS (
                        SELECT 1
                        FROM STANDARBIAYABRGDET sd
                        WHERE sd.ITEMNO = i.ITEMNO
                          AND COALESCE(sd.NEWCOST, 0) > 0
                    )
                    AND NOT EXISTS (
                        SELECT 1
                        FROM ITEMHIST ih
                        WHERE ih.ITEMNO = i.ITEMNO
                          AND COALESCE(ih.COST, 0) > 0
                    )
                """)
            elif value.startswith("Standarisasi No :"):
                stb_values.append(value.replace("Standarisasi No :", "", 1).strip())
            else:
                lowered_value = str(value or "").strip().lower()
                if lowered_value:
                    if lowered_value in "hpp metode fifo":
                        cost_conditions.append("""
                            NOT EXISTS (
                                SELECT 1
                                FROM STANDARBIAYABRGDET sd
                                WHERE sd.ITEMNO = i.ITEMNO
                                  AND COALESCE(sd.NEWCOST, 0) > 0
                            )
                            AND EXISTS (
                                SELECT 1
                                FROM ITEMHIST ih
                                WHERE ih.ITEMNO = i.ITEMNO
                                  AND COALESCE(ih.COST, 0) > 0
                            )
                        """)
                    if lowered_value in "standarisasi no :" or lowered_value in "stb":
                        cost_conditions.append("""
                            EXISTS (
                                SELECT 1
                                FROM STANDARBIAYABRGDET sd
                                WHERE sd.ITEMNO = i.ITEMNO
                                  AND COALESCE(sd.NEWCOST, 0) > 0
                            )
                        """)
                    cost_conditions.append("""
                        EXISTS (
                            SELECT 1
                            FROM STANDARBIAYABRGDET sd
                            WHERE sd.ITEMNO = i.ITEMNO
                              AND COALESCE(sd.NEWCOST, 0) > 0
                              AND LOWER(sd.NOSTANDARBRG) CONTAINING LOWER(?)
                        )
                    """)
                    params.append(value)
        if stb_values:
            cost_conditions.append(f"""
                EXISTS (
                    SELECT 1
                    FROM STANDARBIAYABRGDET sd
                    WHERE sd.ITEMNO = i.ITEMNO
                      AND COALESCE(sd.NEWCOST, 0) > 0
                      AND sd.NOSTANDARBRG IN ({_build_in_clause(stb_values)})
                )
            """)
            params.extend(stb_values)
        if cost_conditions:
            conditions.append(f"({' OR '.join(cost_conditions)})")

    return " AND ".join(conditions), params


def _stock_order_clause(sort_field="", sort_order="", code_product_expr="CAST('' AS VARCHAR(255))"):
    direction = "DESC" if sort_order == "descend" else "ASC"
    stock_qty_expr = _easy_stock_expr("i.ITEMNO")
    stock_note_expr = f"CASE WHEN COALESCE(i.MINIMUMQTY, 0) > 0 AND {stock_qty_expr} < COALESCE(i.MINIMUMQTY, 0) THEN 0 ELSE 1 END"
    cost_description_expr = """
        CASE
            WHEN EXISTS (
                SELECT 1
                FROM STANDARBIAYABRGDET sd
                WHERE sd.ITEMNO = i.ITEMNO
                  AND COALESCE(sd.NEWCOST, 0) > 0
            ) THEN 0
            WHEN EXISTS (
                SELECT 1
                FROM ITEMHIST ih
                WHERE ih.ITEMNO = i.ITEMNO
                  AND COALESCE(ih.COST, 0) > 0
            ) THEN 1
            ELSE 2
        END
    """
    order_map = {
        "itemno": "i.ITEMNO",
        "description": "i.ITEMDESCRIPTION",
        "description2": "i.ITEMDESCRIPTION2",
        "quantity": stock_qty_expr,
        "minimum_qty": "COALESCE(i.MINIMUMQTY, 0)",
        "stock_note": stock_note_expr,
        "cost_description": cost_description_expr,
        "code_product": code_product_expr,
        "unit": "i.UNIT1",
        "category": "c.NAME",
    }
    if sort_field not in order_map:
        return "i.ITEMNO"
    return f"{order_map[sort_field]} {direction}, i.ITEMNO ASC"


def _stock_rows_to_records(rows, cost_description_by_item=None):
    cost_description_by_item = cost_description_by_item or {}
    data = []
    for r in rows:
        item_no = str(r[0] or "").strip()
        minimum_qty = float(r[6] or 0)
        quantity = float(r[7] or 0)
        stock_below_minimum = minimum_qty > 0 and quantity < minimum_qty
        data.append({
            "itemno": item_no,
            "description": str(r[1] or "").strip(),
            "description2": str(r[2] or "").strip(),
            "unit": str(r[3] or "").strip(),
            "type": str(r[4] or "").strip(),
            "category": str(r[5] or "").strip(),
            "minimum_qty": minimum_qty,
            "quantity": quantity,
            "cost_description": cost_description_by_item.get(item_no, ""),
            "stock_note": "Stok di bawah minimum" if stock_below_minimum else "",
            "code_product": str(r[8] or "").strip(),
        })
    return data


def _stock_cost_descriptions(cur, item_nos):
    descriptions = {}
    for start in range(0, len(item_nos), 900):
        item_chunk = item_nos[start:start + 900]
        in_clause = _build_in_clause(item_chunk)
        cur.execute(f"""
            SELECT d.ITEMNO, s.NOSTANDARBRG, s.TGLMULAIBRG, s.TGLSTANDARBRG
            FROM STANDARBIAYABRG s
            JOIN STANDARBIAYABRGDET d ON d.NOSTANDARBRG = s.NOSTANDARBRG
            WHERE d.ITEMNO IN ({in_clause})
              AND COALESCE(d.NEWCOST, 0) > 0
            ORDER BY d.ITEMNO, s.TGLMULAIBRG DESC, s.TGLSTANDARBRG DESC, s.NOSTANDARBRG DESC
        """, item_chunk)
        standards_by_item = {}
        for item_no, standard_no, _effective_date, _standard_date in cur.fetchall():
            key = str(item_no or "").strip()
            standard_no = str(standard_no or "").strip()
            if key and standard_no:
                item_standards = standards_by_item.setdefault(key, [])
                if standard_no not in item_standards:
                    item_standards.append(standard_no)
        for key, standard_nos in standards_by_item.items():
            description = f"Standarisasi No :{standard_nos[0]}"
            if len(standard_nos) > 1:
                description += f" | Sebelumnya :{standard_nos[1]}"
            descriptions[key] = description

        cur.execute(f"""
            SELECT ITEMNO, TXDATE, ITEMHISTID
            FROM ITEMHIST
            WHERE ITEMNO IN ({in_clause})
              AND COALESCE(COST, 0) > 0
            ORDER BY ITEMNO, TXDATE DESC, ITEMHISTID DESC
        """, item_chunk)
        for item_no, _tx_date, _itemhist_id in cur.fetchall():
            key = str(item_no or "").strip()
            if key and key not in descriptions:
                descriptions[key] = "HPP Metode FIFO"
    return descriptions


def _stock_item_material_cost_by_item(cur, item_nos):
    fifo_history = {}
    standard_history = {}
    for start in range(0, len(item_nos), 900):
        item_chunk = item_nos[start:start + 900]
        in_clause = _build_in_clause(item_chunk)
        cur.execute(f"""
            SELECT ITEMNO, TXDATE, ITEMHISTID, QUANTITY, COST
            FROM ITEMHIST
            WHERE ITEMNO IN ({in_clause})
              AND COALESCE(COST, 0) <> 0
            ORDER BY ITEMNO, TXDATE, ITEMHISTID
        """, item_chunk)
        for item_no, tx_date, _itemhist_id, quantity, cost in cur.fetchall():
            key = str(item_no or "").strip()
            if key:
                quantity = float(quantity or 0)
                fifo_cost = float(cost or 0)
                if quantity < 0:
                    fifo_cost = abs(fifo_cost / quantity)
                fifo_history.setdefault(key, []).append((fifo_cost, tx_date))

        cur.execute(f"""
            SELECT d.ITEMNO, s.NOSTANDARBRG, d.NEWCOST, s.TGLMULAIBRG, s.TGLSTANDARBRG
            FROM STANDARBIAYABRG s
            JOIN STANDARBIAYABRGDET d ON d.NOSTANDARBRG = s.NOSTANDARBRG
            WHERE d.ITEMNO IN ({in_clause})
              AND COALESCE(d.NEWCOST, 0) > 0
            ORDER BY d.ITEMNO, s.TGLMULAIBRG, s.TGLSTANDARBRG, s.NOSTANDARBRG
        """, item_chunk)
        for item_no, standard_no, new_cost, effective_date, standard_date in cur.fetchall():
            key = str(item_no or "").strip()
            if key:
                standard_history.setdefault(key, []).append((
                    float(new_cost or 0),
                    str(standard_no or "").strip(),
                    effective_date or standard_date,
                ))

    result = {}
    for key in set(fifo_history) | set(standard_history):
        fifo_current = fifo_history[key][-1][0] if fifo_history.get(key) else 0.0
        if standard_history.get(key):
            history = standard_history[key]
            current, standard_no, updated_at = history[-1]
            result[key] = {
                "cost_description": standard_no,
                "harga_awal": fifo_current,
                "harga_terakhir": history[-2][0] if len(history) > 1 else fifo_current,
                "harga_baru": current,
                "no_stb": standard_no,
                "last_updated_txdate": str(updated_at)[:10] if updated_at else "",
            }
        else:
            history = fifo_history[key]
            current, updated_at = history[-1]
            result[key] = {
                "cost_description": "FIFO",
                "harga_awal": current,
                "harga_terakhir": current,
                "harga_baru": current,
                "no_stb": "",
                "last_updated_txdate": str(updated_at)[:10] if updated_at else "",
            }
    return result


def _is_stock_code_search(value):
    value = str(value or "").strip()
    if not value or not any(char.isalpha() for char in value):
        return False
    return value.endswith("-") or ("-" in value and any(char.isdigit() for char in value))


def _get_stock_search_fallback(cur, search, limit, offset, code_product_expr, filters=None, date_from="", date_to=""):
    search = str(search or "").strip()
    if not search:
        return [], 0
    is_code_search = _is_stock_code_search(search)
    normalized_search = _normalize_stock_code_search(search)
    normalized_itemno_expr = _stock_normalized_code_expr("i.ITEMNO")
    normalized_code_product_expr = _stock_normalized_code_expr(code_product_expr)
    token_values = [
        token for token in "".join(ch if ch.isalnum() else " " for ch in search).split()
        if len(token) >= 2
    ] if not is_code_search else []
    token_condition = ""
    token_params = []
    if token_values:
        token_fields = " || ' ' || ".join([
            "COALESCE(i.ITEMNO, '')",
            "COALESCE(i.ITEMDESCRIPTION, '')",
            "COALESCE(i.ITEMDESCRIPTION2, '')",
            f"COALESCE({code_product_expr}, '')",
        ])
        token_condition = " OR (" + " AND ".join([f"LOWER({token_fields}) CONTAINING LOWER(?)" for _ in token_values]) + ")"
        token_params = token_values

    code_filter_conditions, code_filter_params = _stock_code_product_filter_clause(filters, code_product_expr)
    extra_filter_conditions = list(code_filter_conditions)
    extra_filter_params = list(code_filter_params)
    category_values = (filters or {}).get("category") or []
    normal_categories = [value for value in category_values if value != "__EMPTY__"]
    category_conditions = []
    if normal_categories:
        category_conditions.append(f"COALESCE(c.NAME, '') IN ({_build_in_clause(normal_categories)})")
        extra_filter_params.extend(normal_categories)
    if "__EMPTY__" in category_values:
        category_conditions.append("COALESCE(c.NAME, '') = ''")
    if category_conditions:
        extra_filter_conditions.append(f"({' OR '.join(category_conditions)})")
    cost_values = (filters or {}).get("cost_description") or []
    search_cost_conditions = []
    if "__STANDARDIZED__" in cost_values:
        search_cost_conditions.append("""
            EXISTS (
                SELECT 1 FROM STANDARBIAYABRGDET sd
                WHERE sd.ITEMNO = i.ITEMNO AND COALESCE(sd.NEWCOST, 0) > 0
            )
        """)
    if "__UNSTANDARDIZED__" in cost_values:
        search_cost_conditions.append("""
            NOT EXISTS (
                SELECT 1 FROM STANDARBIAYABRGDET sd
                WHERE sd.ITEMNO = i.ITEMNO AND COALESCE(sd.NEWCOST, 0) > 0
            )
        """)
    if "HPP Metode FIFO" in cost_values:
        search_cost_conditions.append("""
            NOT EXISTS (
                SELECT 1 FROM STANDARBIAYABRGDET sd
                WHERE sd.ITEMNO = i.ITEMNO AND COALESCE(sd.NEWCOST, 0) > 0
            )
            AND EXISTS (
                SELECT 1 FROM ITEMHIST ih
                WHERE ih.ITEMNO = i.ITEMNO AND COALESCE(ih.COST, 0) > 0
            )
        """)
    if "__EMPTY__" in cost_values:
        search_cost_conditions.append("""
            NOT EXISTS (
                SELECT 1 FROM STANDARBIAYABRGDET sd
                WHERE sd.ITEMNO = i.ITEMNO AND COALESCE(sd.NEWCOST, 0) > 0
            )
            AND NOT EXISTS (
                SELECT 1 FROM ITEMHIST ih
                WHERE ih.ITEMNO = i.ITEMNO AND COALESCE(ih.COST, 0) > 0
            )
        """)
    if search_cost_conditions:
        extra_filter_conditions.append(f"({' OR '.join(search_cost_conditions)})")
    extra_conditions = ""
    if extra_filter_conditions:
        extra_conditions = " AND " + " AND ".join(extra_filter_conditions)

    if is_code_search:
        code_prefix = search if search.endswith("-") else f"{search}-"
        code_where_sql = f"""
            i.ITEMNO IS NOT NULL
            AND COALESCE(i.SUSPENDED, 0) = 0
            {extra_conditions}
            AND (
                UPPER(i.ITEMNO) = UPPER(?)
                OR UPPER(i.ITEMNO) STARTING WITH UPPER(?)
                OR UPPER({code_product_expr}) = UPPER(?)
                OR UPPER({code_product_expr}) STARTING WITH UPPER(?)
            )
        """
        code_params = extra_filter_params + [search, code_prefix, search, code_prefix]
        cur.execute(f"""
            SELECT COUNT(*)
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            WHERE {code_where_sql}
        """, code_params)
        code_total = int(cur.fetchone()[0] or 0)
        if code_total:
            cur.execute(f"""
                SELECT FIRST ? SKIP ?
                    i.ITEMNO, i.ITEMDESCRIPTION, i.ITEMDESCRIPTION2,
                    i.UNIT1, i.TIPEPERSEDIAAN, c.NAME, i.MINIMUMQTY,
                    {_easy_stock_expr("i.ITEMNO")},
                    {code_product_expr}
                FROM ITEM i
                LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
                WHERE {code_where_sql}
                ORDER BY
                    CASE
                        WHEN UPPER(i.ITEMNO) = UPPER(?) THEN 0
                        WHEN UPPER({code_product_expr}) = UPPER(?) THEN 1
                        ELSE 2
                    END,
                    i.ITEMNO
            """, [limit, offset] + code_params + [search, search])
            return cur.fetchall(), code_total

    if is_code_search:
        code_prefix = search if search.endswith("-") else f"{search}-"
        search_condition = f"""(
            UPPER(i.ITEMNO) = UPPER(?)
            OR UPPER(i.ITEMNO) STARTING WITH UPPER(?)
            OR UPPER({code_product_expr}) = UPPER(?)
            OR UPPER({code_product_expr}) STARTING WITH UPPER(?)
        )"""
        search_params = [search, code_prefix, search, code_prefix]
    else:
        search_condition = f"""(
            LOWER(i.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
            OR LOWER(i.ITEMDESCRIPTION2) CONTAINING LOWER(?)
            OR LOWER({code_product_expr}) CONTAINING LOWER(?)
            OR {normalized_itemno_expr} CONTAINING ?
            OR {normalized_code_product_expr} CONTAINING ?
            {token_condition}
        )"""
        search_params = [
            search, search, search, search,
            normalized_search, normalized_search,
        ] + token_params

    where_sql = f"""
        i.ITEMNO IS NOT NULL
        AND COALESCE(i.SUSPENDED, 0) = 0
        {extra_conditions}
        AND {search_condition}
    """
    params = extra_filter_params + search_params
    cur.execute(f"""
        SELECT COUNT(*)
        FROM ITEM i
        LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
        WHERE {where_sql}
    """, params)
    total = int(cur.fetchone()[0] or 0)
    cur.execute(f"""
        SELECT FIRST ? SKIP ?
            i.ITEMNO, i.ITEMDESCRIPTION, i.ITEMDESCRIPTION2,
            i.UNIT1, i.TIPEPERSEDIAAN, c.NAME, i.MINIMUMQTY,
            {_easy_stock_expr("i.ITEMNO")},
            {code_product_expr}
        FROM ITEM i
        LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
        WHERE {where_sql}
        ORDER BY
            CASE
                WHEN {normalized_itemno_expr} STARTING WITH ? THEN 0
                WHEN {normalized_code_product_expr} STARTING WITH ? THEN 1
                WHEN {normalized_itemno_expr} CONTAINING ? THEN 2
                WHEN {normalized_code_product_expr} CONTAINING ? THEN 3
                WHEN LOWER(i.ITEMNO) CONTAINING LOWER(?) THEN 4
                ELSE 5
            END,
            i.ITEMNO
    """, [limit, offset] + params + [
        normalized_search, normalized_search,
        normalized_search, normalized_search,
        search,
    ])
    return cur.fetchall(), total


def get_stock_data(search="", offset=0, limit=50, filters=None, include_total=False, sort_field="", sort_order=""):
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        code_product_expr = _stock_code_product_expr(cur)
        where_sql, where_params = _stock_where_clause(search, filters, code_product_expr)

        if search:
            rows, total = _get_stock_search_fallback(cur, search, limit, offset, code_product_expr, filters)
            item_nos = [str(r[0] or "").strip() for r in rows if str(r[0] or "").strip()]
            cost_description_by_item = _stock_cost_descriptions(cur, item_nos)
            con.close()
            data = _stock_rows_to_records(rows, cost_description_by_item)
            if include_total:
                return {"data": data, "total": total}
            return data

        total = None
        if include_total:
            cur.execute(f"""
                SELECT COUNT(*)
                FROM ITEM i
                LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
                WHERE {where_sql}
            """, where_params)
            total = int(cur.fetchone()[0] or 0)

        order_sql = _stock_order_clause(sort_field, sort_order, code_product_expr)
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                i.ITEMNO, i.ITEMDESCRIPTION, i.ITEMDESCRIPTION2,
                i.UNIT1, i.TIPEPERSEDIAAN, c.NAME, i.MINIMUMQTY,
                {_easy_stock_expr("i.ITEMNO")},
                {code_product_expr}
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            WHERE {where_sql}
            ORDER BY {order_sql}
        """, [limit, offset] + where_params)
        rows = cur.fetchall()
        if search and not rows:
            rows, total = _get_stock_search_fallback(cur, search, limit, offset, code_product_expr, filters)
        item_nos = [str(r[0] or "").strip() for r in rows if str(r[0] or "").strip()]
        cost_description_by_item = _stock_cost_descriptions(cur, item_nos)
        con.close()
        data = _stock_rows_to_records(rows, cost_description_by_item)
        if include_total:
            return {"data": data, "total": total if total is not None else len(data)}
        return data
    except Exception as e:
        print(f"Error get_stock_data: {e}")
        return {"data": [], "total": 0} if include_total else []


def _aggregate_stock_item_material(rows):
    by_item = {row["itemno"]: row for row in rows}
    children_by_root = {}
    for row in rows:
        roots = [root for root in by_item if row["itemno"].startswith(f"{root}-")]
        if roots:
            children_by_root.setdefault(max(roots, key=len), []).append(row)

    hidden = set()
    for root_no, children in children_by_root.items():
        root = by_item[root_no]
        if float(root.get("stok_satuan_1") or 0) != 0:
            continue

        stock_by_unit = {}
        total_value = float(root.get("total_nilai_stock") or 0)
        for child in children:
            unit = str(child.get("satuan_1") or child.get("unit") or "").strip()
            if unit:
                stock_by_unit[unit] = stock_by_unit.get(unit, 0) + float(child.get("stok_satuan_1") or 0)
            total_value += float(child.get("total_nilai_stock") or 0)
            hidden.add(child["itemno"])

        root_unit = str(root.get("satuan_1") or root.get("unit") or "").strip()
        if root_unit in stock_by_unit:
            root["stok_satuan_1"] = round(stock_by_unit.pop(root_unit), 4)
            root["quantity"] = root["stok_satuan_1"]

        for slot in (2, 3):
            slot_unit = str(root.get(f"satuan_{slot}") or "").strip()
            if slot_unit in stock_by_unit:
                root[f"stok_satuan_{slot}"] = round(stock_by_unit.pop(slot_unit), 4)
            elif stock_by_unit:
                unit, stock = next(iter(stock_by_unit.items()))
                stock_by_unit.pop(unit)
                root[f"satuan_{slot}"] = unit
                root[f"stok_satuan_{slot}"] = round(stock, 4)

        root["total_nilai_stock"] = round(total_value, 2)

    data = [row for row in rows if row["itemno"] not in hidden]
    return {"data": data, "total": len(data)}


def get_stock_item_material_data(search="", offset=0, limit=50, filters=None, sort_field="", sort_order="", aggregate=False):
    result = get_stock_data(search, offset, limit, filters, True, sort_field, sort_order)
    rows = result.get("data", [])
    item_nos = [row["itemno"] for row in rows if row.get("itemno")]
    cost_by_item = {}
    stock_units_by_item = {}
    if item_nos:
        con = fdb.connect(**DB_CONFIG)
        try:
            cur = con.cursor()
            cost_by_item = _stock_item_material_cost_by_item(cur, item_nos)
            unit_exprs = _fifo_item_unit_exprs(cur)
            for start in range(0, len(item_nos), 900):
                chunk = item_nos[start:start + 900]
                cur.execute(f"""
                    SELECT
                        i.ITEMNO,
                        i.UNIT1,
                        {unit_exprs["unit2"]},
                        {unit_exprs["unit3"]},
                        {unit_exprs["ratio2"]},
                        {unit_exprs["ratio3"]}
                    FROM ITEM i
                    WHERE i.ITEMNO IN ({_build_in_clause(chunk)})
                """, chunk)
                for item_no, unit1, unit2, unit3, ratio2, ratio3 in cur.fetchall():
                    stock_units_by_item[str(item_no or "").strip()] = {
                        "satuan_1": str(unit1 or "").strip(),
                        "satuan_2": str(unit2 or "").strip(),
                        "satuan_3": str(unit3 or "").strip(),
                        "ratio_2": float(ratio2 or 0),
                        "ratio_3": float(ratio3 or 0),
                    }
        finally:
            con.close()
    fields = (
        "category", "description", "description2", "itemno", "minimum_qty",
        "quantity", "unit",
    )
    data = []
    for row in rows:
        cost = cost_by_item.get(row["itemno"], {})
        units = stock_units_by_item.get(row["itemno"], {})
        quantity = float(row.get("quantity") or 0)
        item = {key: row.get(key) for key in fields}
        item.update({
            "cost_description": cost.get("cost_description", ""),
            "harga_awal": cost.get("harga_awal", 0.0),
            "harga_terakhir": cost.get("harga_terakhir", 0.0),
            "harga_baru": cost.get("harga_baru", 0.0),
            "total_nilai_stock": round(quantity * float(cost.get("harga_baru") or 0), 2),
            "last_updated_txdate": cost.get("last_updated_txdate", ""),
            "no_stb": cost.get("no_stb", ""),
            "satuan_1": units.get("satuan_1", row.get("unit", "")),
            "stok_satuan_1": round(quantity, 4),
            "satuan_2": units.get("satuan_2", ""),
            "stok_satuan_2": (
                None if not units.get("satuan_2")
                else round(_fifo_convert_stock(quantity, units.get("ratio_2")) or 0, 4)
            ),
            "satuan_3": units.get("satuan_3", ""),
            "stok_satuan_3": (
                None if not units.get("satuan_3")
                else round(_fifo_convert_stock(quantity, units.get("ratio_3")) or 0, 4)
            ),
        })
        data.append(item)
    if aggregate:
        return _aggregate_stock_item_material(data)
    return {"data": data, "total": int(result.get("total") or 0)}


_STOCK_SUMMARY_CACHE = {}


def get_stock_summary(categories=None):
    category_key = tuple(sorted(
        str(value).strip() for value in (categories or []) if str(value).strip()
    ))
    cached_summary = _STOCK_SUMMARY_CACHE.get(category_key)
    if cached_summary and time.time() < cached_summary["expires_at"]:
        return cached_summary["data"]
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        base_where = """
            COALESCE(i.ITEMTYPE, 0) = 0
            AND COALESCE(i.SUSPENDED, 0) = 0
            AND COALESCE(UPPER(TRIM(c.NAME)), '') NOT IN ('CF', 'MF')
        """
        categories = list(category_key)
        base_params = []
        if categories:
            base_where += f" AND COALESCE(c.NAME, '') IN ({_build_in_clause(categories)})"
            base_params.extend(categories)

        cur.execute(f"""
            SELECT COUNT(*)
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            WHERE {base_where}
        """, base_params)
        total_items = int(cur.fetchone()[0] or 0)

        cur.execute(f"""
            SELECT COALESCE(c.NAME, 'Tanpa Kategori'), COUNT(*)
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            WHERE {base_where}
            GROUP BY COALESCE(c.NAME, 'Tanpa Kategori')
            ORDER BY COUNT(*) DESC, COALESCE(c.NAME, 'Tanpa Kategori')
        """, base_params)
        categories = [
            {"category": str(category or "Tanpa Kategori").strip(), "count": int(count or 0)}
            for category, count in cur.fetchall()
        ]

        cur.execute(f"""
            SELECT COUNT(DISTINCT i.ITEMNO)
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            JOIN STANDARBIAYABRGDET d ON d.ITEMNO = i.ITEMNO
            WHERE {base_where}
              AND COALESCE(d.NEWCOST, 0) > 0
        """, base_params)
        standardized_items = int(cur.fetchone()[0] or 0)

        cur.execute(f"""
            SELECT i.ITEMNO, COALESCE(i.MINIMUMQTY, 0)
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            WHERE {base_where}
              AND COALESCE(i.MINIMUMQTY, 0) > 0
        """, base_params)
        minimum_by_item = {
            str(item_no or "").strip(): float(minimum_qty or 0)
            for item_no, minimum_qty in cur.fetchall()
            if str(item_no or "").strip()
        }
        stock_by_item = {}
        minimum_item_nos = list(minimum_by_item)
        for start in range(0, len(minimum_item_nos), 900):
            item_chunk = minimum_item_nos[start:start + 900]
            cur.execute(f"""
                SELECT ITEMNO, SUM(QTY)
                FROM SALDO_WHS
                WHERE ITEMNO IN ({_build_in_clause(item_chunk)})
                GROUP BY ITEMNO
            """, item_chunk)
            for item_no, quantity in cur.fetchall():
                stock_by_item[str(item_no or "").strip()] = float(quantity or 0)
        below_minimum_items = sum(
            1
            for item_no, minimum_qty in minimum_by_item.items()
            if stock_by_item.get(item_no, 0) < minimum_qty
        )

        con.close()
        result = {
            "total_items": total_items,
            "category_count": len(categories),
            "categories": categories,
            "standardized_items": standardized_items,
            "unstandardized_items": max(total_items - standardized_items, 0),
            "below_minimum_items": below_minimum_items,
        }
        _STOCK_SUMMARY_CACHE[category_key] = {
            "data": result,
            "expires_at": time.time() + 300,
        }
        return result
    except Exception as e:
        print(f"Error get_stock_summary: {e}")
        return {
            "total_items": 0,
            "category_count": 0,
            "categories": [],
            "standardized_items": 0,
            "unstandardized_items": 0,
            "below_minimum_items": 0,
        }


def get_dashboard_stock_summary(cur):
    cur.execute("""
        SELECT
            COUNT(*),
            COUNT(DISTINCT i.CATEGORYID),
            SUM(CASE WHEN COALESCE(i.MINIMUMQTY, 0) > 0 THEN 1 ELSE 0 END)
        FROM ITEM i
        WHERE COALESCE(i.ITEMTYPE, 0) = 0
          AND COALESCE(i.SUSPENDED, 0) = 0
    """)
    row = cur.fetchone() or [0, 0, 0]
    total_items = int(row[0] or 0)
    category_count = int(row[1] or 0)
    minimum_configured_items = int(row[2] or 0)

    cur.execute("""
        SELECT COUNT(DISTINCT ITEMNO)
        FROM STANDARBIAYABRGDET
        WHERE COALESCE(NEWCOST, 0) > 0
    """)
    standardized_items = int((cur.fetchone() or [0])[0] or 0)

    return {
        "total": total_items,
        "kosong": 0,
        "ada": total_items,
        "total_items": total_items,
        "category_count": category_count,
        "categories": [],
        "standardized_items": standardized_items,
        "below_minimum_items": 0,
        "minimum_configured_items": minimum_configured_items,
    }


_STOCK_FILTER_OPTIONS_CACHE = {"expires_at": 0, "data": None}


def get_stock_filter_options():
    now = time.time()
    cached_options = _STOCK_FILTER_OPTIONS_CACHE.get("data")
    if cached_options and now < float(_STOCK_FILTER_OPTIONS_CACHE.get("expires_at") or 0):
        return cached_options

    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        options = {
            "itemno": [],
            "description": [],
            "description2": [],
            "quantity": [],
            "minimum_qty": [],
            "code_product": [],
            "stock_note": [
                {"text": "Stok di bawah minimum", "value": "Stok di bawah minimum"},
                {"text": "(Kosong)", "value": "__EMPTY__"},
            ],
            "cost_description": [
                {"text": "HPP Metode FIFO", "value": "HPP Metode FIFO"},
                {"text": "Standarisasi", "value": "Standarisasi"},
                {"text": "(Kosong)", "value": "__EMPTY__"},
            ],
            "unit": [],
            "category": [],
        }

        code_product_expr = _stock_code_product_expr(cur)
        cur.execute(f"""
            SELECT DISTINCT {code_product_expr}
            FROM ITEM i
            WHERE COALESCE(i.SUSPENDED, 0) = 0
              AND COALESCE(TRIM({code_product_expr}), '') <> ''
        """)
        token_values = set()
        for row in cur.fetchall():
            token_values.update(_split_code_product_tokens(row[0]))
        options["code_product"] = [
            {"text": token, "value": token}
            for token in sorted(token_values)
        ]

        con.close()
        _STOCK_FILTER_OPTIONS_CACHE["data"] = options
        _STOCK_FILTER_OPTIONS_CACHE["expires_at"] = time.time() + 600
        return options
    except Exception as e:
        print(f"Error get_stock_filter_options: {e}")
        return {}

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/stock")
@jwt_required()
def api_stock():
    if not check_permission("stock"):
        return jsonify({"message": "Akses ditolak"}), 403
    search = request.args.get("search", "")
    offset = int(request.args.get("offset", 0))
    limit  = int(request.args.get("limit", 50))
    include_total = request.args.get("include_total") in ("1", "true", "yes")
    filters = {
        "itemno": _split_filter_values(request.args.get("itemno")),
        "description": _split_filter_values(request.args.get("description")),
        "description2": _split_filter_values(request.args.get("description2")),
        "quantity": _split_filter_values(request.args.get("quantity")),
        "minimum_qty": _split_filter_values(request.args.get("minimum_qty")),
        "stock_note": _split_filter_values(request.args.get("stock_note")),
        "code_product": _split_filter_values(request.args.get("code_product")),
        "cost_description": _split_filter_values(request.args.get("cost_description")),
        "unit": _split_filter_values(request.args.get("unit")),
        "category": _split_filter_values(request.args.get("category")),
    }
    sort_field = request.args.get("sort_field", "")
    sort_order = request.args.get("sort_order", "")
    result = get_stock_data(
        search=search,
        offset=offset,
        limit=limit,
        filters=filters,
        include_total=include_total,
        sort_field=sort_field,
        sort_order=sort_order,
    )
    if include_total:
        return jsonify({
            "data": filter_record_columns("stock", result.get("data", [])),
            "total": int(result.get("total") or 0),
        })
    return jsonify(filter_record_columns("stock", result))


@app.route("/api/stock-item-material")
@jwt_required()
def api_stock_item_material():
    if not check_permission("stock"):
        return jsonify({"message": "Akses ditolak"}), 403
    filters = {
        key: _split_filter_values(request.args.get(key))
        for key in (
            "itemno", "description", "description2", "quantity", "minimum_qty",
            "stock_note", "code_product", "cost_description", "unit", "category",
        )
    }
    return jsonify(get_stock_item_material_data(
        search=request.args.get("search", ""),
        offset=int(request.args.get("offset", 0)),
        limit=int(request.args.get("limit", 50)),
        filters=filters,
        sort_field=request.args.get("sort_field", ""),
        sort_order=request.args.get("sort_order", ""),
        aggregate=request.args.get("aggregate", "").lower() in {"1", "true", "yes"},
    ))


@app.route("/api/stock/export")
@jwt_required()
def api_stock_export():
    if not check_permission("stock"):
        return jsonify({"message": "Akses ditolak"}), 403
    search = request.args.get("search", "")
    filters = {
        "itemno": _split_filter_values(request.args.get("itemno")),
        "description": _split_filter_values(request.args.get("description")),
        "description2": _split_filter_values(request.args.get("description2")),
        "quantity": _split_filter_values(request.args.get("quantity")),
        "minimum_qty": _split_filter_values(request.args.get("minimum_qty")),
        "stock_note": _split_filter_values(request.args.get("stock_note")),
        "code_product": _split_filter_values(request.args.get("code_product")),
        "cost_description": _split_filter_values(request.args.get("cost_description")),
        "unit": _split_filter_values(request.args.get("unit")),
        "category": _split_filter_values(request.args.get("category")),
    }
    result = get_stock_data(
        search=search,
        offset=0,
        limit=500000,
        filters=filters,
        include_total=False,
        sort_field=request.args.get("sort_field", ""),
        sort_order=request.args.get("sort_order", ""),
    )
    data = filter_record_columns("stock", result)
    return jsonify({"data": data, "total_rows": len(data)})


@app.route("/api/stock/summary")
@jwt_required()
def api_stock_summary():
    if not check_permission("stock"):
        return jsonify({"message": "Akses ditolak"}), 403
    return jsonify(get_stock_summary(
        _split_filter_values(request.args.get("category"))
    ))


@app.route("/api/stock/filter-options")
@jwt_required()
def api_stock_filter_options():
    if not check_permission("stock"):
        return jsonify({"message": "Akses ditolak"}), 403
    return jsonify(get_stock_filter_options())


@app.route("/api/stock/debug-item")
@jwt_required()
def api_stock_debug_item():
    user = get_current_user()
    if user.get("role") != "admin":
        return jsonify({"message": "Akses ditolak"}), 403
    item_no = request.args.get("itemno", "").strip()
    if not item_no:
        return jsonify({"message": "itemno wajib diisi"}), 400
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        code_expr = _stock_code_product_expr(cur)
        cur.execute(f"""
            SELECT FIRST 1
                i.ITEMNO,
                i.ITEMDESCRIPTION,
                i.ITEMDESCRIPTION2,
                i.ITEMTYPE,
                i.SUSPENDED,
                c.NAME,
                i.UNIT1,
                {code_expr},
                {_easy_stock_expr("i.ITEMNO")}
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            WHERE UPPER(i.ITEMNO) = UPPER(?)
        """, [item_no])
        row = cur.fetchone()
        con.close()
        if not row:
            return jsonify({"found": False, "itemno": item_no})
        category = str(row[5] or "").strip()
        return jsonify({
            "found": True,
            "itemno": str(row[0] or "").strip(),
            "description": str(row[1] or "").strip(),
            "description2": str(row[2] or "").strip(),
            "itemtype": row[3],
            "suspended": row[4],
            "category": category,
            "unit": str(row[6] or "").strip(),
            "code_product": str(row[7] or "").strip(),
            "quantity": float(row[8] or 0),
            "included_when_searching": int(row[3] or 0) == 0 and int(row[4] or 0) == 0,
            "excluded_from_default_list": category.upper() in ("CF", "MF"),
        })
    except Exception as e:
        print(f"Error api_stock_debug_item: {e}")
        return jsonify({"message": str(e)}), 500


# ─── SIINAS ──────────────────────────────────────────────────────────────────

def _warehouse_qty_column(warehouse_id, wareitem_columns):
    try:
        column = f"QTY{int(warehouse_id):04d}"
    except (TypeError, ValueError):
        return None
    return column if column in wareitem_columns else None


def _warehouse_balance_expr(warehouse_id, item_expr):
    return _warehouse_stock_expr(warehouse_id, item_expr)


def _gudang_stock_expr(warehouse_id, item_expr="i.ITEMNO"):
    return _warehouse_stock_expr(warehouse_id, item_expr)


def _gudang_balance_source_sql(warehouse_id=None):
    warehouse_filter = ""
    if warehouse_id is not None:
        warehouse_id = int(warehouse_id)
        warehouse_filter = f"WHERE sw.WAREHOUSEID = {warehouse_id}"
    return f"""
        SELECT sw.WAREHOUSEID, sw.ITEMNO, SUM(sw.QTY) AS QTY
        FROM SALDO_WHS sw
        {warehouse_filter}
        GROUP BY sw.WAREHOUSEID, sw.ITEMNO
    """


def _item_balance_quantity_expr(item_expr="i.ITEMNO"):
    month_terms = " + ".join(
        f"CASE WHEN EXTRACT(MONTH FROM CURRENT_DATE) >= {month} THEN COALESCE(ib.AMOUNT{month}, 0) ELSE 0 END"
        for month in range(1, 13)
    )
    return f"""
        COALESCE((
            SELECT COALESCE(ib.OPENINGBAL, 0) + {month_terms}
            FROM ITEMBALANCE ib
            WHERE ib.ITEMNO = {item_expr}
              AND ib.GLYEAR = EXTRACT(YEAR FROM CURRENT_DATE)
        ), 0)
    """


def _build_gudang_rows(cur, search="", offset=0, limit=50, include_total=False):
    cur.execute("""
        SELECT WAREHOUSEID, NAME, DESCRIPTION, ADDRESS1, ADDRESS2, ADDRESS3,
               PIC, BRANCHCODEWH, SUSPENDED
        FROM WAREHS
        ORDER BY NAME
    """)
    warehouses = cur.fetchall()
    warehouse_columns = [
        {
            "warehouse_id": int(row[0] or 0),
            "name": str(row[1] or "").strip(),
            "field": f"qty_{int(row[0] or 0)}",
        }
        for row in warehouses
    ]
    stock_totals = {column["warehouse_id"]: [0, 0.0] for column in warehouse_columns}
    cur.execute(f"""
        SELECT stock.WAREHOUSEID, COUNT(*), COALESCE(SUM(stock.QTY), 0)
        FROM ({_gudang_balance_source_sql()}) stock
        JOIN ITEM i ON i.ITEMNO = stock.ITEMNO
        WHERE ABS(COALESCE(stock.QTY, 0)) > 0.000001
        GROUP BY stock.WAREHOUSEID
    """)
    for warehouse_id, total_items, total_qty in cur.fetchall():
        warehouse_key = int(warehouse_id or 0)
        if warehouse_key in stock_totals:
            stock_totals[warehouse_key] = [int(total_items or 0), float(total_qty or 0)]

    rows = []
    for row in warehouses:
        warehouse_id = int(row[0] or 0)
        total_items, total_qty = stock_totals.get(warehouse_id, (0, 0.0))

        address = ", ".join(
            part for part in [
                str(row[3] or "").strip(),
                str(row[4] or "").strip(),
                str(row[5] or "").strip(),
            ]
            if part
        )
        rows.append({
            "warehouse_id": warehouse_id,
            "name": str(row[1] or "").strip(),
            "description": str(row[2] or "").strip(),
            "address": address,
            "pic": str(row[6] or "").strip(),
            "branch_code": str(row[7] or "").strip(),
            "status": "Nonaktif" if int(row[8] or 0) else "Aktif",
            "total_items": total_items,
            "total_qty": round(total_qty, 4),
        })

    term = str(search or "").strip().lower()
    if term:
        rows = [
            row for row in rows
            if term in str(row.get("warehouse_id", "")).lower()
            or term in str(row.get("name", "")).lower()
            or term in str(row.get("description", "")).lower()
            or term in str(row.get("address", "")).lower()
            or term in str(row.get("pic", "")).lower()
            or term in str(row.get("branch_code", "")).lower()
            or term in str(row.get("status", "")).lower()
        ]

    total = len(rows)
    page_rows = rows[offset:offset + limit] if limit else rows
    result = {"data": page_rows}
    if include_total:
        result["total"] = total
        result["summary"] = {
            "total_warehouses": total,
            "active_warehouses": sum(1 for row in rows if row["status"] == "Aktif"),
            "total_items": sum(int(row.get("total_items") or 0) for row in rows),
            "total_qty": round(sum(float(row.get("total_qty") or 0) for row in rows), 4),
        }
    return result


def _get_gudang_info(cur, warehouse_id):
    cur.execute("""
        SELECT WAREHOUSEID, NAME, DESCRIPTION, SUSPENDED
        FROM WAREHS
        WHERE WAREHOUSEID = ?
    """, [warehouse_id])
    row = cur.fetchone()
    if not row:
        return None
    return {
        "warehouse_id": int(row[0] or 0),
        "name": str(row[1] or "").strip(),
        "description": str(row[2] or "").strip(),
        "status": "Nonaktif" if int(row[3] or 0) else "Aktif",
    }


def _get_gudang_qty_columns(cur):
    cur.execute("""
        SELECT WAREHOUSEID, NAME
        FROM WAREHS
        ORDER BY NAME
    """)
    warehouses = []
    for row in cur.fetchall():
        warehouse_id = int(row[0] or 0)
        warehouses.append({
            "warehouse_id": warehouse_id,
            "name": str(row[1] or "").strip(),
            "field": f"qty_{warehouse_id}",
        })
    return warehouses


def _gudang_item_where(search, qty_expr, code_product_expr, require_stock=True):
    conditions = []
    params = []
    if require_stock:
        conditions.append(f"ABS({qty_expr}) > 0.000001")
    if search:
        normalized_search = _normalize_stock_code_search(search)
        normalized_itemno_expr = _stock_normalized_code_expr("i.ITEMNO")
        normalized_code_product_expr = _stock_normalized_code_expr(code_product_expr)
        conditions.append(f"""(
            LOWER(CAST(i.ITEMNO AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST(COALESCE(i.ITEMDESCRIPTION, '') AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST(COALESCE(i.ITEMDESCRIPTION2, '') AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST(COALESCE(i.UNIT1, '') AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST(COALESCE(c.NAME, '') AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST({code_product_expr} AS VARCHAR(255))) CONTAINING LOWER(?)
            OR {normalized_itemno_expr} CONTAINING ?
            OR {normalized_code_product_expr} CONTAINING ?
        )""")
        params.extend([
            search, search, search, search, search, search,
            normalized_search, normalized_search,
        ])
    return " AND ".join(conditions) if conditions else "1 = 1", params


def _fetch_page_gudang_quantities(cur, warehouse_columns, item_nos):
    item_nos = [str(item_no or "").strip() for item_no in item_nos if str(item_no or "").strip()]
    if not item_nos:
        return {}

    empty_quantities = {column["field"]: 0.0 for column in warehouse_columns}
    raw_quantities = {item_no: dict(empty_quantities) for item_no in item_nos}
    field_by_warehouse = {
        int(column["warehouse_id"]): column["field"]
        for column in warehouse_columns
    }
    placeholders = ",".join("?" for _ in item_nos)
    cur.execute(f"""
        SELECT moves.ITEMNO, moves.WAREHOUSEID, SUM(moves.QTY) AS QTY
        FROM SALDO_WHS moves
        JOIN ITEM i ON i.ITEMNO = moves.ITEMNO
        WHERE moves.ITEMNO IN ({placeholders})
        GROUP BY moves.ITEMNO, moves.WAREHOUSEID
    """, item_nos)
    for item_no, warehouse_id, qty in cur.fetchall():
        item_key = str(item_no or "").strip()
        field = field_by_warehouse.get(int(warehouse_id or 0))
        if item_key in raw_quantities and field:
            raw_quantities[item_key][field] = float(qty or 0)
    return raw_quantities


def _gudang_item_rows(rows, warehouse, warehouse_columns, qty_by_item=None):
    qty_by_item = qty_by_item or {}
    data = []
    for row in rows:
        item_no = str(row[0] or "").strip()
        item_quantities = qty_by_item.get(item_no, {})
        selected_qty = float(row[4] or 0)
        if item_no in qty_by_item:
            selected_qty = float(qty_by_item[item_no].get(f"qty_{warehouse['warehouse_id']}", selected_qty) or 0)
        record = {
            "warehouse_id": warehouse["warehouse_id"],
            "warehouse_name": warehouse["name"],
            "itemno": item_no,
            "description": str(row[1] or "").strip(),
            "unit": str(row[2] or "").strip(),
            "category": str(row[3] or "").strip(),
            "quantity": selected_qty,
            "code_product": str(row[5] or "").strip(),
            "total_quantity": float(row[6] or 0),
            "warehouse_quantities": [],
        }
        for warehouse_column in warehouse_columns:
            qty = float(item_quantities.get(warehouse_column["field"], 0) or 0)
            record[warehouse_column["field"]] = qty
            record["warehouse_quantities"].append({
                "warehouse_id": warehouse_column["warehouse_id"],
                "name": warehouse_column["name"],
                "field": warehouse_column["field"],
                "quantity": qty,
            })
        data.append(record)
    return data


def _warehouse_balance_source_sql(warehouse_id):
    warehouse_id = int(warehouse_id)
    return """
        SELECT stock.ITEMNO AS itemno, stock.QTY AS qty
        FROM ({balance_sql}) stock
    """.format(balance_sql=_gudang_balance_source_sql(warehouse_id))


def _fetch_gudang_items(warehouse_id, search="", offset=0, limit=50, include_total=False):
    con = connect_easy_db()
    cur = con.cursor()
    warehouse = _get_gudang_info(cur, warehouse_id)
    if not warehouse:
        con.close()
        return None

    qty_expr = "COALESCE(whs.QTY, 0)"
    total_qty_expr = _easy_stock_expr("i.ITEMNO")
    code_product_expr = _stock_code_product_expr(cur)
    warehouse_columns = _get_gudang_qty_columns(cur)
    balance_sql = _gudang_balance_source_sql(warehouse_id)
    item_where_sql, params = _gudang_item_where(search, qty_expr, code_product_expr, require_stock=True)
    where_sql = f"""
        {item_where_sql}
    """
    from_sql = """
        FROM ({balance_sql}) whs
        JOIN ITEM i ON i.ITEMNO = whs.ITEMNO
        LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
    """.format(balance_sql=balance_sql)

    total = None
    summary = None
    if include_total:
        cur.execute(f"""
            SELECT COUNT(*), COALESCE(SUM({qty_expr}), 0)
            {from_sql}
            WHERE {where_sql}
        """, params)
        row = cur.fetchone() or [0, 0]
        total = int(row[0] or 0)
        summary = {
            "total_items": total,
            "total_qty": round(float(row[1] or 0), 4),
        }

    paging_sql = "FIRST ? SKIP ?" if limit else ""
    paging_params = [limit, offset] if limit else []
    cur.execute(f"""
        SELECT {paging_sql}
            i.ITEMNO,
            i.ITEMDESCRIPTION,
            i.UNIT1,
            c.NAME,
            {qty_expr},
            {code_product_expr},
            {total_qty_expr}
        {from_sql}
        WHERE {where_sql}
        ORDER BY i.ITEMNO
    """, paging_params + params)
    rows = cur.fetchall()
    qty_by_item = _fetch_page_gudang_quantities(cur, warehouse_columns, [row[0] for row in rows])
    con.close()
    result = {
        "warehouse": warehouse,
        "warehouses": [
            {
                "warehouse_id": column["warehouse_id"],
                "name": column["name"],
                "field": column["field"],
            }
            for column in warehouse_columns
        ],
        "data": _gudang_item_rows(rows, warehouse, warehouse_columns, qty_by_item),
    }
    if include_total:
        result["total"] = total
        result["summary"] = summary
    return result


def _easy_item_type_label(value):
    try:
        return {
            0: "Persediaan",
            1: "Non-Persediaan",
            2: "Servis",
            3: "Grup",
        }.get(int(value or 0), str(value or ""))
    except (TypeError, ValueError):
        return str(value or "")


def _easy_inventory_type_label(value):
    try:
        return {
            0: "Barang Jadi",
            1: "Barang Lain-Lain",
            2: "Barang Setengah Jadi",
            3: "Bahan Baku Pembantu",
            4: "Bahan Baku",
        }.get(int(value or 0), str(value or ""))
    except (TypeError, ValueError):
        return str(value or "")


def _fetch_easy_accounting_items(search="", offset=0, limit=50, include_total=False, hide_zero=False):
    con = connect_easy_db()
    cur = con.cursor()
    code_product_expr = _stock_code_product_expr(cur)
    stock_qty_expr = "COALESCE(i.QUANTITY, 0)"
    conditions = [
        "COALESCE(i.SUSPENDED, 0) = 0",
        "COALESCE(i.ITEMTYPE, 0) = 0",
    ]
    params = []
    if hide_zero:
        conditions.append(f"ABS({stock_qty_expr}) > 0.000001")
    if search:
        normalized_search = _normalize_stock_code_search(search)
        normalized_itemno_expr = _stock_normalized_code_expr("i.ITEMNO")
        normalized_code_product_expr = _stock_normalized_code_expr(code_product_expr)
        conditions.append(f"""(
            LOWER(CAST(i.ITEMNO AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST(COALESCE(i.ITEMDESCRIPTION, '') AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST(COALESCE(i.ITEMDESCRIPTION2, '') AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST(COALESCE(i.UNIT1, '') AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST(COALESCE(c.NAME, '') AS VARCHAR(255))) CONTAINING LOWER(?)
            OR LOWER(CAST({code_product_expr} AS VARCHAR(255))) CONTAINING LOWER(?)
            OR {normalized_itemno_expr} CONTAINING ?
            OR {normalized_code_product_expr} CONTAINING ?
        )""")
        params.extend([
            search, search, search, search, search, search,
            normalized_search, normalized_search,
        ])

    where_sql = " AND ".join(conditions)
    total = None
    if include_total:
        cur.execute(f"""
            SELECT COUNT(*)
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            WHERE {where_sql}
        """, params)
        total = int((cur.fetchone() or [0])[0] or 0)

    paging_sql = "FIRST ? SKIP ?" if limit else ""
    paging_params = [limit, offset] if limit else []
    cur.execute(f"""
        SELECT {paging_sql}
            i.ITEMNO,
            i.ITEMDESCRIPTION,
            i.ITEMDESCRIPTION2,
            {stock_qty_expr},
            i.UNIT1,
            {code_product_expr},
            i.ITEMTYPE,
            c.NAME,
            i.TIPEPERSEDIAAN,
            COALESCE(i.SUSPENDED, 0)
        FROM ITEM i
        LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
        WHERE {where_sql}
        ORDER BY i.ITEMNO
    """, paging_params + params)
    raw_rows = cur.fetchall()
    warehouse_columns = _get_gudang_qty_columns(cur)
    qty_by_item = _fetch_page_gudang_quantities(cur, warehouse_columns, [row[0] for row in raw_rows])
    rows = []
    for index, row in enumerate(raw_rows, start=offset + 1):
        item_no = str(row[0] or "").strip()
        item_quantities = qty_by_item.get(item_no, {})
        record = {
            "row_no": index,
            "itemno": item_no,
            "description": str(row[1] or "").strip(),
            "description2": str(row[2] or "").strip(),
            "quantity": round(float(row[3] or 0), 4),
            "unit": str(row[4] or "").strip(),
            "code_product": str(row[5] or "").strip(),
            "item_type": _easy_item_type_label(row[6]),
            "category": str(row[7] or "").strip(),
            "inventory_type": _easy_inventory_type_label(row[8]),
            "suspended": int(row[9] or 0),
            "warehouse_quantities": [],
        }
        for warehouse_column in warehouse_columns:
            qty = round(float(item_quantities.get(warehouse_column["field"], 0) or 0), 4)
            record[warehouse_column["field"]] = qty
            record["warehouse_quantities"].append({
                "warehouse_id": warehouse_column["warehouse_id"],
                "name": warehouse_column["name"],
                "field": warehouse_column["field"],
                "quantity": qty,
            })
        rows.append(record)
    con.close()
    result = {
        "data": rows,
        "warehouses": [
            {
                "warehouse_id": column["warehouse_id"],
                "name": column["name"],
                "field": column["field"],
            }
            for column in warehouse_columns
        ],
    }
    if include_total:
        result["total"] = total
    return result


def _fetch_item_warehouse_breakdown(item_no):
    normalized_item_no = str(item_no or "").strip()
    if not normalized_item_no:
        return None

    con = connect_easy_db()
    cur = con.cursor()
    cur.execute("""
        SELECT FIRST 1 ITEMNO, ITEMDESCRIPTION, ITEMDESCRIPTION2, UNIT1
        FROM ITEM
        WHERE UPPER(TRIM(ITEMNO)) = UPPER(TRIM(?))
    """, [normalized_item_no])
    item = cur.fetchone()
    if not item:
        con.close()
        return None

    cur.execute("""
        SELECT
            wh.WAREHOUSEID,
            wh.NAME,
            COALESCE((
                SELECT SUM(sw.QTY)
                FROM SALDO_WHS sw
                WHERE sw.WAREHOUSEID = wh.WAREHOUSEID
                  AND UPPER(TRIM(sw.ITEMNO)) = UPPER(TRIM(?))
            ), 0)
        FROM WAREHS wh
        WHERE wh.WAREHOUSEID IS NOT NULL
        ORDER BY
            CASE WHEN UPPER(TRIM(wh.NAME)) = 'CENTRE' THEN 0 ELSE 1 END,
            CASE UPPER(TRIM(wh.NAME))
                WHEN 'PUTAT' THEN 1
                WHEN 'PRODUKSI' THEN 2
                WHEN 'SURABAYA' THEN 3
                WHEN 'SETENGAH JADI' THEN 4
                ELSE 5
            END,
            wh.NAME
    """, [normalized_item_no])
    warehouses = [
        {
            "warehouse_id": int(row[0] or 0),
            "warehouse_name": str(row[1] or "").strip(),
            "quantity": round(float(row[2] or 0), 4),
        }
        for row in cur.fetchall()
    ]
    con.close()
    return {
        "itemno": str(item[0] or "").strip(),
        "description": str(item[1] or "").strip(),
        "description2": str(item[2] or "").strip(),
        "unit": str(item[3] or "").strip(),
        "total_quantity": round(sum(row["quantity"] for row in warehouses), 4),
        "warehouses": warehouses,
    }


@app.route("/api/gudang")
@jwt_required()
def api_gudang():
    if not check_permission("gudang"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))
        include_total = request.args.get("include_total", "0") == "1"

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        result = _build_gudang_rows(cur, search, offset, limit, include_total)
        con.close()

        data = filter_record_columns("gudang", result.get("data", []))
        if include_total:
            return jsonify({
                "data": data,
                "total": result.get("total", len(data)),
                "summary": result.get("summary", {}),
            })
        return jsonify(data)
    except Exception as e:
        print(f"Error api_gudang: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)})


@app.route("/api/gudang/export")
@jwt_required()
def api_gudang_export():
    if not check_permission("gudang"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        result = _build_gudang_rows(cur, search, 0, 0, True)
        con.close()
        return jsonify({
            "data": filter_record_columns("gudang", result.get("data", [])),
            "total_rows": result.get("total", 0),
            "summary": result.get("summary", {}),
        })
    except Exception as e:
        print(f"Error api_gudang_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "summary": {}, "error": str(e)})


@app.route("/api/gudang/items")
@jwt_required()
def api_gudang_easy_items():
    if not check_permission("gudang"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        result = _fetch_easy_accounting_items(
            search=request.args.get("search", ""),
            offset=int(request.args.get("offset", 0)),
            limit=int(request.args.get("limit", 50)),
            include_total=request.args.get("include_total", "0") == "1",
            hide_zero=request.args.get("hide_zero", "0") == "1",
        )
        data = filter_record_columns("gudang", result.get("data", []))
        if "total" in result:
            return jsonify({
                "data": data,
                "warehouses": result.get("warehouses", []),
                "total": result.get("total", len(data)),
            })
        return jsonify({
            "data": data,
            "warehouses": result.get("warehouses", []),
        })
    except Exception as e:
        print(f"Error api_gudang_easy_items: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)}), 500


@app.route("/api/gudang/items/<path:item_no>/warehouses")
@jwt_required()
def api_gudang_item_warehouses(item_no):
    if not check_permission("gudang"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        result = _fetch_item_warehouse_breakdown(item_no)
        if not result:
            return jsonify({"message": "Barang tidak ditemukan"}), 404
        return jsonify(result)
    except Exception as e:
        print(f"Error api_gudang_item_warehouses: {e}")
        return jsonify({"warehouses": [], "error": str(e)}), 500


@app.route("/api/gudang/<int:warehouse_id>/items")
@jwt_required()
def api_gudang_items(warehouse_id):
    if not check_permission("gudang"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))
        include_total = request.args.get("include_total", "0") == "1"
        result = _fetch_gudang_items(warehouse_id, search, offset, limit, include_total)
        if result is None:
            return jsonify({"message": "Gudang tidak ditemukan"}), 404
        data = filter_record_columns("gudang", result.get("data", []))
        if include_total:
            return jsonify({
                "warehouse": result.get("warehouse", {}),
                "warehouses": result.get("warehouses", []),
                "data": data,
                "total": result.get("total", len(data)),
                "summary": result.get("summary", {}),
            })
        return jsonify({
            "warehouse": result.get("warehouse", {}),
            "warehouses": result.get("warehouses", []),
            "data": data,
        })
    except Exception as e:
        print(f"Error api_gudang_items: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)}), 500


@app.route("/api/gudang/<int:warehouse_id>/items/export")
@jwt_required()
def api_gudang_items_export(warehouse_id):
    if not check_permission("gudang"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        result = _fetch_gudang_items(
            warehouse_id,
            search=request.args.get("search", ""),
            offset=0,
            limit=0,
            include_total=True,
        )
        if result is None:
            return jsonify({"message": "Gudang tidak ditemukan"}), 404
        return jsonify({
            "warehouse": result.get("warehouse", {}),
            "warehouses": result.get("warehouses", []),
            "data": filter_record_columns("gudang", result.get("data", [])),
            "total_rows": result.get("total", 0),
            "summary": result.get("summary", {}),
        })
    except Exception as e:
        print(f"Error api_gudang_items_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "summary": {}, "error": str(e)}), 500


SIINAS_EXTRA_FIELD_LABELS = {
    "ITEMRESERVED1": "Code Product",
    "ITEMRESERVED2": "Category Product",
    "ITEMRESERVED3": "FSA",
    "ITEMRESERVED4": "HS Code",
    "ITEMRESERVED5": "KBLI",
    "ITEMRESERVED6": "Product",
    "RESERVED1": "Code Product",
    "RESERVED2": "Category Product",
    "RESERVED3": "FSA",
    "RESERVED4": "HS Code",
    "RESERVED5": "KBLI",
    "RESERVED6": "Product",
}


def _siinas_pick_column(columns, candidates):
    column_set = set(columns)
    return next((column for column in candidates if column in column_set), None)


def _siinas_extra_columns(columns):
    extras = []
    for column in columns:
        upper = column.upper()
        if (
            upper.startswith("ITEMRESERVED")
            or upper.startswith("RESERVED")
            or upper.startswith("USERFIELD")
            or upper.startswith("CUSTOMFIELD")
            or upper in ("FSA", "HSCODE", "HS_CODE", "KBLI", "CODEPRODUCT", "CATEGORYPRODUCT", "PRODUCT")
        ):
            extras.append(column)
    return extras


def _siinas_extra_key(column):
    return f"extra_{str(column or '').strip().lower()}"


def _siinas_extra_label(column):
    upper = str(column or "").strip().upper()
    return SIINAS_EXTRA_FIELD_LABELS.get(upper, upper.replace("_", " ").title())


def _siinas_value(row_map, *columns):
    for column in columns:
        if column and column in row_map:
            value = str(row_map.get(column) or "").strip()
            if value:
                return value
    return ""


def _siinas_barang_order_clause(sort_field, sort_order, mapping):
    direction = "DESC" if sort_order == "descend" else "ASC"
    order_map = {
        "no_urut": "i.ITEMNO",
        "no_barang": "i.ITEMNO",
        "deskripsi_persediaan": "i.ITEMDESCRIPTION",
        "kode_barang_jadi": mapping.get("code_product_expr"),
        "jenis_barang_jadi": mapping.get("category_product_expr"),
        "fsa": mapping.get("fsa_expr"),
        "hs_code": mapping.get("hs_code_expr"),
        "kbli": mapping.get("kbli_expr"),
        "barang_jadi": mapping.get("product_expr"),
        "jenis_persediaan": "c.NAME",
        "akun_persediaan": mapping.get("account_name_expr"),
        "nama_pemasok_barang": mapping.get("supplier_expr"),
        "unit_1": "i.UNIT1",
        "rasio_2_barang": mapping.get("ratio2_expr"),
        "unit_2": mapping.get("unit2_expr"),
        "rasio_3_barang": mapping.get("ratio3_expr"),
        "unit_3": mapping.get("unit3_expr"),
    }
    expr = order_map.get(sort_field) or "i.ITEMNO"
    return f"{expr} {direction}, i.ITEMNO ASC"


def _siinas_add_resolver(resolvers, cur, table_name, required_columns, sql, source):
    if _table_has_columns(cur, table_name, required_columns):
        resolvers.append((source, sql))


def _siinas_build_doc_resolvers(cur):
    itemhist_resolvers = []
    invoice_resolvers = []

    if _table_has_columns(cur, "PRODRESULTDET", ("ITEMHISTID", "PRODRESULTID")) and _table_has_columns(cur, "PRODRESULT", ("ID", "RESULTNO")):
        itemhist_resolvers.append(("PRODRESULT", """
            SELECT FIRST 1 pr.RESULTNO
            FROM PRODRESULTDET prd
            JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
            WHERE prd.ITEMHISTID = ?
            ORDER BY pr.RESULTDATE DESC, pr.RESULTNO DESC
        """))

    if _table_has_columns(cur, "ARINVDET", ("ITEMHISTID", "ARINVOICEID")) and _table_has_columns(cur, "ARINV", ("ARINVOICEID", "INVOICENO")):
        itemhist_resolvers.append(("ARINV", """
            SELECT FIRST 1 ar.INVOICENO
            FROM ARINVDET det
            JOIN ARINV ar ON ar.ARINVOICEID = det.ARINVOICEID
            WHERE det.ITEMHISTID = ?
            ORDER BY ar.INVOICEDATE DESC, ar.INVOICENO DESC
        """))

    if _table_has_columns(cur, "MATRLSDET", ("ITEMHISTID", "MATRLSID")) and _table_has_columns(cur, "MATRLS", ("ID", "RELEASENO")):
        itemhist_resolvers.append(("MATRLS", """
            SELECT FIRST 1 m.RELEASENO
            FROM MATRLSDET det
            JOIN MATRLS m ON m.ID = det.MATRLSID
            WHERE det.ITEMHISTID = ?
            ORDER BY m.RELEASEDATE DESC, m.RELEASENO DESC
        """))

    if _table_has_columns(cur, "APITMDET", ("ITEMHISTID", "APINVOICEID")) and _table_has_columns(cur, "APINV", ("APINVOICEID", "INVOICENO")):
        itemhist_resolvers.append(("APINV", """
            SELECT FIRST 1 ai.INVOICENO
            FROM APITMDET det
            JOIN APINV ai ON ai.APINVOICEID = det.APINVOICEID
            WHERE det.ITEMHISTID = ?
            ORDER BY ai.INVOICEDATE DESC, ai.INVOICENO DESC
        """))

    if _table_has_columns(cur, "ITADJDET", ("ITEMHISTID", "ITEMADJID")) and _table_has_columns(cur, "ITEMADJ", ("ITEMADJID", "ADJNO")):
        itemhist_resolvers.append(("ITEMADJ", """
            SELECT FIRST 1 adj.ADJNO
            FROM ITADJDET det
            JOIN ITEMADJ adj ON adj.ITEMADJID = det.ITEMADJID
            WHERE det.ITEMHISTID = ?
            ORDER BY adj.ADJDATE DESC, adj.ADJNO DESC
        """))

    if _table_has_columns(cur, "ITEMADJDET", ("ITEMHISTID", "ITEMADJID")):
        for doc_column in ("ADJNO", "ADJUSTNO", "FORMNO", "NOFORM", "TRANSACTIONNO"):
            if _table_has_columns(cur, "ITEMADJ", ("ID", doc_column)):
                itemhist_resolvers.append(("ITEMADJ", f"""
                    SELECT FIRST 1 adj.{doc_column}
                    FROM ITEMADJDET det
                    JOIN ITEMADJ adj ON adj.ID = det.ITEMADJID
                    WHERE det.ITEMHISTID = ?
                    ORDER BY adj.ID DESC
                """))
                break

    if _table_has_columns(cur, "ARINV", ("ARINVOICEID", "INVOICENO")):
        invoice_resolvers.append(("ARINV_HEADER", """
            SELECT FIRST 1 ar.INVOICENO
            FROM ARINV ar
            WHERE ar.ARINVOICEID = ?
            ORDER BY ar.INVOICEDATE DESC, ar.INVOICENO DESC
        """))
        for det_id_column in ("ID", "ARINVDETID"):
            if _table_has_columns(cur, "ARINVDET", (det_id_column, "ARINVOICEID")):
                invoice_resolvers.append(("ARINV_DET", f"""
                    SELECT FIRST 1 ar.INVOICENO
                    FROM ARINVDET det
                    JOIN ARINV ar ON ar.ARINVOICEID = det.ARINVOICEID
                    WHERE det.{det_id_column} = ?
                    ORDER BY ar.INVOICEDATE DESC, ar.INVOICENO DESC
                """))
                break
    if _table_has_columns(cur, "APINV", ("APINVOICEID", "INVOICENO")):
        invoice_resolvers.append(("APINV_HEADER", """
            SELECT FIRST 1 ai.INVOICENO
            FROM APINV ai
            WHERE ai.APINVOICEID = ?
            ORDER BY ai.INVOICEDATE DESC, ai.INVOICENO DESC
        """))
        for det_id_column in ("ID", "APITMDETID"):
            if _table_has_columns(cur, "APITMDET", (det_id_column, "APINVOICEID")):
                invoice_resolvers.append(("APINV_DET", f"""
                    SELECT FIRST 1 ai.INVOICENO
                    FROM APITMDET det
                    JOIN APINV ai ON ai.APINVOICEID = det.APINVOICEID
                    WHERE det.{det_id_column} = ?
                    ORDER BY ai.INVOICEDATE DESC, ai.INVOICENO DESC
                """))
                break
    if _table_has_columns(cur, "PRODRESULTDET", ("ID", "PRODRESULTID")) and _table_has_columns(cur, "PRODRESULT", ("ID", "RESULTNO")):
        invoice_resolvers.append(("PRODRESULT_DET", """
            SELECT FIRST 1 pr.RESULTNO
            FROM PRODRESULTDET prd
            JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
            WHERE prd.ID = ?
            ORDER BY pr.RESULTDATE DESC, pr.RESULTNO DESC
        """))
    if _table_has_columns(cur, "MATRLSDET", ("ID", "MATRLSID")) and _table_has_columns(cur, "MATRLS", ("ID", "RELEASENO")):
        invoice_resolvers.append(("MATRLS_DET", """
            SELECT FIRST 1 m.RELEASENO
            FROM MATRLSDET det
            JOIN MATRLS m ON m.ID = det.MATRLSID
            WHERE det.ID = ?
            ORDER BY m.RELEASEDATE DESC, m.RELEASENO DESC
        """))

    return itemhist_resolvers, invoice_resolvers


def _siinas_resolve_doc_no(cur, itemhist_resolvers, invoice_resolvers, itemhist_id, invoice_id, description):
    for source_id, source_value in (("ITEMHISTID", itemhist_id), ("INVOICEID", invoice_id)):
        if not source_value:
            continue
        resolvers = itemhist_resolvers if source_id == "ITEMHISTID" else invoice_resolvers
        for source, sql in resolvers:
            try:
                cur.execute(sql, [source_value])
                row = cur.fetchone()
                value = str(row[0] or "").strip() if row else ""
                if value:
                    return value
            except Exception as resolver_error:
                print(f"Error resolve siinas doc no {source}: {resolver_error}")
    return _extract_easy_doc_no(description)


def _siinas_person_country_expr(person_columns, alias="pd"):
    country_col = _match_column(person_columns, (
        "COUNTRY", "COUNTRYNAME", "NEGARA", "NATION", "NATIONALITY",
        "BILLTOCOUNTRY", "SHIPTOCOUNTRY",
    ))
    return f"CAST({alias}.{_identifier(country_col)} AS VARCHAR(255))" if country_col else "''"


def _siinas_resolve_party_by_doc_no(cur, doc_no):
    doc_no = str(doc_no or "").strip()
    if not doc_no or not _table_exists(cur, "PERSONDATA"):
        return "", ""

    person_columns = _get_table_columns(cur, "PERSONDATA")
    person_name_col = _match_column(person_columns, ("NAME", "PERSONNAME", "COMPANYNAME"))
    if not person_name_col:
        return "", ""
    country_expr = _siinas_person_country_expr(person_columns)

    lookups = []
    if _table_has_columns(cur, "ARINV", ("INVOICENO", "CUSTOMERID")):
        lookups.append(("""
            SELECT FIRST 1 pd.{name_col}, {country_expr}
            FROM ARINV ar
            LEFT JOIN PERSONDATA pd ON pd.ID = ar.CUSTOMERID
            WHERE ar.INVOICENO = ?
            ORDER BY ar.INVOICEDATE DESC
        """, [doc_no]))
    if _table_has_columns(cur, "APINV", ("INVOICENO", "VENDORID")):
        lookups.append(("""
            SELECT FIRST 1 pd.{name_col}, {country_expr}
            FROM APINV ai
            LEFT JOIN PERSONDATA pd ON pd.ID = ai.VENDORID
            WHERE ai.INVOICENO = ?
            ORDER BY ai.INVOICEDATE DESC
        """, [doc_no]))

    safe_name_col = _identifier(person_name_col)
    for sql_template, params in lookups:
        try:
            cur.execute(sql_template.format(name_col=safe_name_col, country_expr=country_expr), params)
            row = cur.fetchone()
            if row:
                return str(row[0] or "").strip(), str(row[1] or "").strip()
        except Exception as party_error:
            print(f"Error resolve siinas party {doc_no}: {party_error}")
    return "", ""


def _get_siinas_barang(search="", offset=0, limit=50, sort_field="", sort_order=""):
    con = fdb.connect(**DB_CONFIG)
    cur = con.cursor()
    try:
        item_columns = _get_table_columns(cur, "ITEM")
        extra_columns = _siinas_extra_columns(item_columns)

        unit2_col = _siinas_pick_column(item_columns, ("UNIT2", "ITEMUNIT2", "SECONDUNIT"))
        unit3_col = _siinas_pick_column(item_columns, ("UNIT3", "ITEMUNIT3", "THIRDUNIT"))
        ratio2_col = _siinas_pick_column(item_columns, ("RATIO2", "UNITRATIO2", "RATIOUNIT2"))
        ratio3_col = _siinas_pick_column(item_columns, ("RATIO3", "UNITRATIO3", "RATIOUNIT3"))
        account_col = _siinas_pick_column(item_columns, (
            "INVENTORYACCOUNT", "INVENTORYACCOUNTNO", "INVENTORYGLACCOUNT",
            "INVENTORYGLACCOUNTNO", "INVENTORYGLACCNT", "INVENTORYACCNT",
            "INVACCOUNT", "INVACCOUNTNO", "INVGLACCOUNT", "INVGLACCOUNTNO",
            "GLACCOUNT", "ACCOUNTNO", "ACCOUNTID", "INVENTORYACCOUNTID",
            "INVACCOUNTID", "GLACCOUNTID",
        ))

        material_account_name_expr = "NULL"
        material_account_joins = []
        if account_col and _table_exists(cur, "GLACCNT"):
            glaccnt_columns = _get_table_columns(cur, "GLACCNT")
            account_name_col = _match_column(glaccnt_columns, ("ACCOUNTNAME", "GLACCOUNTNAME", "NAME", "DESCRIPTION"))
            account_no_col = _match_column(glaccnt_columns, ("GLACCOUNT", "ACCOUNTNO", "GLACCOUNTNO", "CODE"))
            account_id_col = _match_column(glaccnt_columns, ("GLACCOUNTID", "ACCOUNTID", "ID"))
            if account_name_col and (account_no_col or account_id_col):
                join_col = account_id_col if account_col.upper().endswith("ID") and account_id_col else account_no_col
                material_account_name_expr = f"ga.{_identifier(account_name_col)}"
                material_account_joins.append(
                    "LEFT JOIN GLACCNT ga ON CAST(ga.%s AS VARCHAR(255)) = CAST(i.%s AS VARCHAR(255))"
                    % (_identifier(join_col), _identifier(account_col))
                )

        material_account_display_expr = f"""
            COALESCE(
                NULLIF(TRIM(CAST(({material_account_name_expr}) AS VARCHAR(255))), ''),
                CASE
                    WHEN NULLIF(TRIM(COALESCE(c.NAME, '')), '') IS NOT NULL
                    THEN 'Persediaan ' || TRIM(c.NAME)
                    ELSE ''
                END
            )
        """
        account_col = _siinas_pick_column(item_columns, (
            "INVENTORYACCOUNT", "INVENTORYACCOUNTNO", "INVENTORYGLACCOUNT",
            "INVENTORYGLACCOUNTNO", "INVENTORYGLACCNT", "INVENTORYACCNT",
            "INVACCOUNT", "INVACCOUNTNO", "INVGLACCOUNT", "INVGLACCOUNTNO",
            "GLACCOUNT", "ACCOUNTNO", "ACCOUNTID", "INVENTORYACCOUNTID",
            "INVACCOUNTID", "GLACCOUNTID",
        ))
        supplier_col = _siinas_pick_column(item_columns, (
            "VENDORNAME", "SUPPLIERNAME", "PREFERREDVENDOR", "PREFEREDVENDOR",
            "PREFERREDVENDORID", "PREFEREDVENDORID", "PREFERREDVENDORNO", "PREFEREDVENDORNO",
            "PREFERREDVENDORCODE", "PREFEREDVENDORCODE", "PREFERREDVENDORSUPPLIER",
            "PREFERREDVENDORSUPPLIERID", "PREFERREDVENDORSUPPLIERNO",
            "PREFERREDSUPPLIER", "PREFEREDSUPPLIER", "PREFERREDSUPPLIERID",
            "PREFEREDSUPPLIERID", "PREFERREDSUPPLIERNO", "PREFEREDSUPPLIERNO",
            "PREFVENDORID", "PREFVENDORNO", "DEFAULTVENDORID", "DEFAULTVENDORNO",
            "PREFSUPPLIERID", "PREFSUPPLIERNO", "DEFAULTSUPPLIERID", "DEFAULTSUPPLIERNO",
            "VENDOR", "VENDORID", "VENDORNO", "SUPPLIER", "SUPPLIERID", "SUPPLIERNO",
            "PERSONID", "PERSONNO",
        ))
        account_name_expr = "NULL"
        account_joins = []
        if account_col and _table_exists(cur, "GLACCNT"):
            glaccnt_columns = _get_table_columns(cur, "GLACCNT")
            account_name_col = _match_column(glaccnt_columns, ("ACCOUNTNAME", "GLACCOUNTNAME", "NAME", "DESCRIPTION"))
            account_no_col = _match_column(glaccnt_columns, ("GLACCOUNT", "ACCOUNTNO", "GLACCOUNTNO", "CODE"))
            account_id_col = _match_column(glaccnt_columns, ("GLACCOUNTID", "ACCOUNTID", "ID"))
            if account_name_col and (account_no_col or account_id_col):
                join_col = account_id_col if account_col.upper().endswith("ID") and account_id_col else account_no_col
                account_name_expr = f"ga.{_identifier(account_name_col)}"
                account_joins.append(
                    "LEFT JOIN GLACCNT ga ON CAST(ga.%s AS VARCHAR(255)) = CAST(i.%s AS VARCHAR(255))"
                    % (_identifier(join_col), _identifier(account_col))
                )

        def col_expr(column):
            return f"CAST(i.{_identifier(column)} AS VARCHAR(255))" if column else "''"

        supplier_expr = col_expr(supplier_col)

        dynamic_columns = [
            column for column in [unit2_col, unit3_col, ratio2_col, ratio3_col, account_col, supplier_col]
            if column
        ]
        for column in extra_columns:
            if column not in dynamic_columns:
                dynamic_columns.append(column)

        dynamic_select = [
            f"CAST(i.{_identifier(column)} AS VARCHAR(255)) AS {_identifier(column)}"
            for column in dynamic_columns
        ]
        select_sql = ",\n                ".join(dynamic_select)
        if select_sql:
            select_sql = ",\n                " + select_sql

        account_display_expr = f"""
            COALESCE(
                NULLIF(TRIM(CAST(({account_name_expr}) AS VARCHAR(255))), ''),
                CASE
                    WHEN NULLIF(TRIM(COALESCE(c.NAME, '')), '') IS NOT NULL
                    THEN 'Persediaan ' || TRIM(c.NAME)
                    ELSE ''
                END
            )
        """
        order_mapping = {
            "code_product_expr": col_expr(_siinas_pick_column(item_columns, ("CODEPRODUCT", "ITEMRESERVED1", "RESERVED1"))),
            "category_product_expr": col_expr(_siinas_pick_column(item_columns, ("CATEGORYPRODUCT", "ITEMRESERVED2", "RESERVED2"))),
            "fsa_expr": col_expr(_siinas_pick_column(item_columns, ("FSA", "ITEMRESERVED3", "RESERVED3"))),
            "hs_code_expr": col_expr(_siinas_pick_column(item_columns, ("HSCODE", "HS_CODE", "ITEMRESERVED4", "RESERVED4"))),
            "kbli_expr": col_expr(_siinas_pick_column(item_columns, ("KBLI", "ITEMRESERVED5", "RESERVED5"))),
            "product_expr": col_expr(_siinas_pick_column(item_columns, ("PRODUCT", "ITEMRESERVED6", "RESERVED6"))),
            "account_name_expr": account_display_expr,
            "supplier_expr": col_expr(supplier_col),
            "unit2_expr": col_expr(unit2_col),
            "unit3_expr": col_expr(unit3_col),
            "ratio2_expr": col_expr(ratio2_col),
            "ratio3_expr": col_expr(ratio3_col),
        }

        where_sql = "COALESCE(i.ITEMTYPE, 0) = 0 AND COALESCE(i.SUSPENDED, 0) = 0"
        params = []
        if search:
            search_clauses = [
                "LOWER(i.ITEMNO) CONTAINING LOWER(?)",
                "LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)",
                "LOWER(i.ITEMDESCRIPTION2) CONTAINING LOWER(?)",
                "LOWER(COALESCE(c.NAME, '')) CONTAINING LOWER(?)",
            ]
            params.extend([search, search, search, search])
            for column in dynamic_columns:
                search_clauses.append(f"LOWER(CAST(i.{_identifier(column)} AS VARCHAR(255))) CONTAINING LOWER(?)")
                params.append(search)
            where_sql += f" AND ({' OR '.join(search_clauses)})"

        cur.execute(f"""
            SELECT COUNT(*)
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            {' '.join(account_joins)}
            WHERE {where_sql}
        """, params)
        total = int(cur.fetchone()[0] or 0)

        order_sql = _siinas_barang_order_clause(sort_field, sort_order, order_mapping)
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                i.ITEMNO,
                i.ITEMDESCRIPTION,
                i.ITEMDESCRIPTION2,
                i.UNIT1,
                c.NAME,
                {account_display_expr} AS AKUNPERSEDIAAN,
                {supplier_expr} AS NAMAPEMASOKBARANG
                {select_sql}
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            {' '.join(account_joins)}
            WHERE {where_sql}
            ORDER BY {order_sql}
        """, [limit, offset] + params)

        rows = cur.fetchall()
        supplier_name_by_ref = {}
        if supplier_col:
            supplier_refs = []
            for row in rows:
                supplier_ref = str(row[6] or "").strip()
                if supplier_ref and supplier_ref not in supplier_refs:
                    supplier_refs.append(supplier_ref)
            if supplier_refs and _table_exists(cur, "PERSONDATA"):
                try:
                    person_columns = _get_table_columns(cur, "PERSONDATA")
                    person_name_col = _match_column(person_columns, ("NAME", "PERSONNAME", "COMPANYNAME"))
                    person_no_col = _match_column(person_columns, ("PERSONNO", "VENDORNO", "SUPPLIERNO", "CODE"))
                    person_id_col = _match_column(person_columns, ("ID", "PERSONID", "VENDORID", "SUPPLIERID"))
                    lookup_conditions = []
                    lookup_params = []
                    for chunk in [supplier_refs[start:start + 900] for start in range(0, len(supplier_refs), 900)]:
                        if not chunk or not person_name_col:
                            continue
                        lookup_conditions = []
                        lookup_params = []
                        if person_no_col:
                            lookup_conditions.append(f"CAST({_identifier(person_no_col)} AS VARCHAR(255)) IN ({_build_in_clause(chunk)})")
                            lookup_params.extend(chunk)
                        if person_id_col:
                            lookup_conditions.append(f"CAST({_identifier(person_id_col)} AS VARCHAR(255)) IN ({_build_in_clause(chunk)})")
                            lookup_params.extend(chunk)
                        if not lookup_conditions:
                            continue
                        select_no = _identifier(person_no_col) if person_no_col else "NULL"
                        select_id = _identifier(person_id_col) if person_id_col else "NULL"
                        cur.execute(f"""
                            SELECT CAST({select_no} AS VARCHAR(255)), CAST({select_id} AS VARCHAR(255)), {_identifier(person_name_col)}
                            FROM PERSONDATA
                            WHERE {' OR '.join(lookup_conditions)}
                        """, lookup_params)
                        for person_no, person_id, person_name in cur.fetchall():
                            name = str(person_name or "").strip()
                            if not name:
                                continue
                            for ref in (str(person_no or "").strip(), str(person_id or "").strip()):
                                if ref:
                                    supplier_name_by_ref[ref] = name
                except Exception as supplier_error:
                    print(f"Error resolve siinas supplier: {supplier_error}")
        data = []
        for index, row in enumerate(rows, start=offset + 1):
            base_len = 7
            row_map = {
                column: row[base_len + column_index]
                for column_index, column in enumerate(dynamic_columns)
            }
            fsa = _siinas_value(row_map, "FSA", "ITEMRESERVED3", "RESERVED3")
            hs_code = _siinas_value(row_map, "HSCODE", "HS_CODE", "ITEMRESERVED4", "RESERVED4")
            kbli = _siinas_value(row_map, "KBLI", "ITEMRESERVED5", "RESERVED5")
            code_product = _siinas_value(row_map, "CODEPRODUCT", "ITEMRESERVED1", "RESERVED1")
            category_product = _siinas_value(row_map, "CATEGORYPRODUCT", "ITEMRESERVED2", "RESERVED2")
            product = _siinas_value(row_map, "PRODUCT", "ITEMRESERVED6", "RESERVED6")

            record = {
                "no_urut": index,
                "no_barang": str(row[0] or "").strip(),
                "deskripsi_persediaan": str(row[1] or "").strip(),
                "kode_barang_jadi": code_product,
                "jenis_barang_jadi": category_product,
                "fsa": fsa,
                "hs_code": hs_code,
                "kbli": kbli,
                "barang_jadi": product,
                "jenis_persediaan": str(row[4] or "").strip(),
                "akun_persediaan": str(row[5] or "").strip(),
                "nama_pemasok_barang": supplier_name_by_ref.get(str(row[6] or "").strip(), str(row[6] or "").strip()),
                "unit_1": str(row[3] or "").strip(),
                "rasio_2_barang": _siinas_value(row_map, ratio2_col),
                "unit_2": _siinas_value(row_map, unit2_col),
                "rasio_3_barang": _siinas_value(row_map, ratio3_col),
                "unit_3": _siinas_value(row_map, unit3_col),
            }
            for column in extra_columns:
                record[_siinas_extra_key(column)] = str(row_map.get(column) or "").strip()
            data.append(record)

        metadata = [
            {"key": _siinas_extra_key(column), "label": _siinas_extra_label(column)}
            for column in extra_columns
        ]
        return {"data": data, "total": total, "extra_columns": metadata}
    finally:
        con.close()


def _get_siinas_valuasi_rinci(search="", offset=0, limit=50, date_from="", date_to=""):
    tx_type_map = {
        "S": "Pengiriman Barang",
        "P": "Penerimaan Barang",
        "AV": "Penyesuaian Persediaan",
        "A": "Penyesuaian Persediaan",
        "AD": "Penyesuaian Persediaan",
        "ADJ": "Penyesuaian Persediaan",
        "TR": "Transfer",
        "R": "Retur",
        "RP": "Retur Pembelian",
        "RS": "Retur Penjualan",
        "WO": "Work Order",
        "FIN": "Hasil Produksi",
        "J": "Job Order",
    }
    con = fdb.connect(**DB_CONFIG)
    meta_cur = con.cursor()
    query_cur = con.cursor()
    resolver_cur = con.cursor()
    try:
        has_invoice_id = _table_has_columns(meta_cur, "ITEMHIST", ("INVOICEID",))
        invoice_id_expr = "h.INVOICEID" if has_invoice_id else "NULL"
        itemhist_resolvers, invoice_resolvers = _siinas_build_doc_resolvers(meta_cur)
        item_columns = _get_table_columns(meta_cur, "ITEM")
        unit3_col = _siinas_pick_column(item_columns, ("UNIT3", "ITEMUNIT3", "THIRDUNIT"))
        ratio3_col = _siinas_pick_column(item_columns, ("RATIO3", "UNITRATIO3", "RATIOUNIT3"))
        account_col = _siinas_pick_column(item_columns, (
            "INVENTORYACCOUNT", "INVENTORYACCOUNTNO", "INVENTORYGLACCOUNT",
            "INVENTORYGLACCOUNTNO", "INVENTORYGLACCNT", "INVENTORYACCNT",
            "INVACCOUNT", "INVACCOUNTNO", "INVGLACCOUNT", "INVGLACCOUNTNO",
            "GLACCOUNT", "ACCOUNTNO", "ACCOUNTID", "INVENTORYACCOUNTID",
            "INVACCOUNTID", "GLACCOUNTID",
        ))
        account_name_expr = "NULL"
        account_joins = []
        if account_col and _table_exists(meta_cur, "GLACCNT"):
            glaccnt_columns = _get_table_columns(meta_cur, "GLACCNT")
            account_name_col = _match_column(glaccnt_columns, ("ACCOUNTNAME", "GLACCOUNTNAME", "NAME", "DESCRIPTION"))
            account_no_col = _match_column(glaccnt_columns, ("GLACCOUNT", "ACCOUNTNO", "GLACCOUNTNO", "CODE"))
            account_id_col = _match_column(glaccnt_columns, ("GLACCOUNTID", "ACCOUNTID", "ID"))
            if account_name_col and (account_no_col or account_id_col):
                join_col = account_id_col if account_col.upper().endswith("ID") and account_id_col else account_no_col
                account_name_expr = f"ga.{_identifier(account_name_col)}"
                account_joins.append(
                    "LEFT JOIN GLACCNT ga ON CAST(ga.%s AS VARCHAR(255)) = CAST(i.%s AS VARCHAR(255))"
                    % (_identifier(join_col), _identifier(account_col))
                )

        def item_col_expr(column):
            return f"CAST(i.{_identifier(column)} AS VARCHAR(255))" if column else "''"

        account_display_expr = f"""
            COALESCE(
                NULLIF(TRIM(CAST(({account_name_expr}) AS VARCHAR(255))), ''),
                CASE
                    WHEN NULLIF(TRIM(COALESCE(c.NAME, '')), '') IS NOT NULL
                    THEN 'Persediaan ' || TRIM(c.NAME)
                    ELSE ''
                END
            )
        """
        where_sql = "h.ITEMNO IS NOT NULL"
        params = []
        if date_from:
            where_sql += " AND h.TXDATE >= ?"
            params.append(date_from)
        if date_to:
            where_sql += " AND h.TXDATE <= ?"
            params.append(date_to)
        if search:
            where_sql += " AND LOWER(h.ITEMNO) CONTAINING LOWER(?)"
            params.append(search)

        query_cur.execute(f"""
            SELECT COUNT(*)
            FROM ITEMHIST h
            LEFT JOIN ITEM i ON i.ITEMNO = h.ITEMNO
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            {' '.join(account_joins)}
            WHERE {where_sql}
        """, params)
        total = int(query_cur.fetchone()[0] or 0)

        query_cur.execute(f"""
            SELECT FIRST ? SKIP ?
                h.TXDATE,
                h.ITEMNO,
                i.ITEMDESCRIPTION,
                h.DESCRIPTION,
                h.TXTYPE,
                h.QUANTITY,
                h.ITEMHISTID,
                {invoice_id_expr},
                {item_col_expr(_siinas_pick_column(item_columns, ("CODEPRODUCT", "ITEMRESERVED1", "RESERVED1")))},
                {item_col_expr(_siinas_pick_column(item_columns, ("CATEGORYPRODUCT", "ITEMRESERVED2", "RESERVED2")))},
                {item_col_expr(_siinas_pick_column(item_columns, ("FSA", "ITEMRESERVED3", "RESERVED3")))},
                {item_col_expr(_siinas_pick_column(item_columns, ("HSCODE", "HS_CODE", "ITEMRESERVED4", "RESERVED4")))},
                {item_col_expr(_siinas_pick_column(item_columns, ("KBLI", "ITEMRESERVED5", "RESERVED5")))},
                {item_col_expr(_siinas_pick_column(item_columns, ("PRODUCT", "ITEMRESERVED6", "RESERVED6")))},
                i.UNIT1,
                c.NAME,
                {account_display_expr},
                {item_col_expr(ratio3_col)}
            FROM ITEMHIST h
            LEFT JOIN ITEM i ON i.ITEMNO = h.ITEMNO
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            {' '.join(account_joins)}
            WHERE {where_sql}
            ORDER BY h.TXDATE DESC, h.ITEMHISTID DESC
        """, [limit, offset] + params)

        data = []
        rows = query_cur.fetchall()
        party_by_doc = {}
        for row in rows:
            quantity = float(row[5] or 0)
            tx_type = str(row[4] or "").strip()
            doc_no = _siinas_resolve_doc_no(resolver_cur, itemhist_resolvers, invoice_resolvers, row[6], row[7], row[3])
            if doc_no not in party_by_doc:
                party_by_doc[doc_no] = _siinas_resolve_party_by_doc_no(resolver_cur, doc_no)
            party_name, party_country = party_by_doc.get(doc_no, ("", ""))
            data.append({
                "tgl_faktur": str(row[0]) if row[0] else "",
                "no_barang": str(row[1] or "").strip(),
                "deskripsi_barang": str(row[2] or "").strip(),
                "kode_barang_jadi": str(row[8] or "").strip(),
                "jenis_barang_jadi": str(row[9] or "").strip(),
                "fsa": str(row[10] or "").strip(),
                "hs_code": str(row[11] or "").strip(),
                "kbli": str(row[12] or "").strip(),
                "barang_jadi": str(row[13] or "").strip(),
                "no_faktur": doc_no,
                "tipe_transaksi": tx_type_map.get(tx_type, tx_type),
                "unit_1": str(row[14] or "").strip(),
                "masuk": quantity if quantity > 0 else 0,
                "keluar": abs(quantity) if quantity < 0 else 0,
                "nama_pelanggan_pemasok": party_name,
                "negara_pelanggan_pemasok": party_country,
                "tipe_persediaan_barang": str(row[15] or "").strip(),
                "akun_persediaan_barang": str(row[16] or "").strip(),
                "rasio_3_barang": str(row[17] or "").strip(),
            })
        return {"data": data, "total": total}
    finally:
        try:
            con.close()
        except Exception as close_error:
            print(f"Error close siinas valuasi connection: {close_error}")


_SIINAS_KG_UNITS = {"KG", "KGS", "KGM"}
_SIINAS_REQUIRED_SATUAN3_UNIT = "KGM"


def _siinas_normalize_unit(value):
    return str(value or "").strip().upper().replace(".", "")


SIINAS_REFERENSI_FILE = Path(__file__).resolve().parent / "data" / "Referensi Data SIinas.xlsx"
SIINAS_VALIDASI_SATUAN3_FILE = Path(__file__).resolve().parent / "data" / "Tabel Barang Lokal.xlsx"


def _xlsx_col_index(cell_ref):
    letters = "".join(ch for ch in str(cell_ref or "") if ch.isalpha()).upper()
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index - 1


def _xlsx_shared_strings(zf):
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    values = []
    for item in root.findall("x:si", ns):
        texts = [node.text or "" for node in item.findall(".//x:t", ns)]
        values.append("".join(texts))
    return values


def _xlsx_cell_value(cell, shared_strings):
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        return "".join(node.text or "" for node in cell.findall(".//x:t", ns)).strip()
    value_node = cell.find("x:v", ns)
    if value_node is None or value_node.text is None:
        return ""
    value = value_node.text
    if cell_type == "s":
        try:
            return str(shared_strings[int(value)] or "").strip()
        except (ValueError, IndexError):
            return ""
    return str(value or "").strip()


@lru_cache(maxsize=1)
def _load_siinas_referensi():
    if not SIINAS_REFERENSI_FILE.exists():
        return {"negara": [], "uraian": []}

    with zipfile.ZipFile(SIINAS_REFERENSI_FILE) as zf:
        shared_strings = _xlsx_shared_strings(zf)
        root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))

    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rows = []
    for row in root.findall(".//x:sheetData/x:row", ns):
        values = {}
        for cell in row.findall("x:c", ns):
            col_index = _xlsx_col_index(cell.attrib.get("r"))
            values[col_index] = _xlsx_cell_value(cell, shared_strings)
        rows.append(values)

    negara = []
    uraian = []
    for row in rows[1:]:
        negara_pemasok = row.get(0, "").strip()
        kode_negara = row.get(1, "").strip()
        if negara_pemasok or kode_negara:
            negara.append({
                "negara_pemasok": negara_pemasok,
                "kode_negara": kode_negara,
            })

        uraian_text = row.get(4, "").strip()
        kode = row.get(5, "").strip()
        if uraian_text or kode:
            uraian.append({
                "uraian": uraian_text,
                "kode": kode,
            })

    return {"negara": negara, "uraian": uraian}


def _siinas_parse_number(value):
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        return float(text.replace(",", "."))
    except ValueError:
        return 0


@lru_cache(maxsize=1)
def _load_siinas_validasi_satuan3_reference():
    if not SIINAS_VALIDASI_SATUAN3_FILE.exists():
        return []

    with zipfile.ZipFile(SIINAS_VALIDASI_SATUAN3_FILE) as zf:
        shared_strings = _xlsx_shared_strings(zf)
        root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))

    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rows = []
    for row in root.findall(".//x:sheetData/x:row", ns):
        values = {}
        for cell in row.findall("x:c", ns):
            col_index = _xlsx_col_index(cell.attrib.get("r"))
            values[col_index] = _xlsx_cell_value(cell, shared_strings)
        rows.append(values)

    result = []
    for row in rows[1:]:
        item_no = str(row.get(1, "") or "").strip()
        if not item_no:
            continue
        result.append({
            "no_urut": _siinas_parse_number(row.get(0, "")),
            "no_barang": item_no,
            "deskripsi_persediaan": str(row.get(2, "") or "").strip(),
            "unit_1": str(row.get(3, "") or "").strip(),
            "rasio_2_barang": _siinas_parse_number(row.get(4, "")),
            "unit_2": str(row.get(5, "") or "").strip(),
            "rasio_3_barang": _siinas_parse_number(row.get(6, "")),
            "unit_3": str(row.get(7, "") or "").strip(),
        })
    return result


def _ensure_siinas_validasi_ratio_override_table():
    con = connect_dashboard_db()
    cur = con.cursor()
    timestamp_type = "TIMESTAMP" if DASHBOARD_DB_KIND == "postgres" else "TEXT"
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS siinas_validasi_ratio_overrides (
            no_barang TEXT PRIMARY KEY,
            rasio_2_barang DOUBLE PRECISION NOT NULL DEFAULT 0,
            rasio_3_barang DOUBLE PRECISION NOT NULL,
            updated_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_by TEXT
        )
    """)
    con.commit()
    con.close()


def _get_siinas_validasi_ratio_overrides():
    _ensure_siinas_validasi_ratio_override_table()
    con = connect_dashboard_db()
    cur = con.cursor()
    try:
        cur.execute("""
            SELECT no_barang, rasio_2_barang, rasio_3_barang, updated_at, updated_by
            FROM siinas_validasi_ratio_overrides
        """)
        return {
            str(row[0] or "").strip(): {
                "rasio_2_barang": float(row[1] or 0),
                "rasio_3_barang": float(row[2] or 0),
                "rasio_diedit": True,
                "rasio_updated_at": str(row[3] or ""),
                "rasio_updated_by": str(row[4] or "").strip(),
            }
            for row in cur.fetchall()
            if str(row[0] or "").strip()
        }
    finally:
        con.close()


def _get_siinas_validasi_satuan3_rows():
    overrides = _get_siinas_validasi_ratio_overrides()
    return [
        {**row, **overrides.get(str(row.get("no_barang") or "").strip(), {})}
        for row in _load_siinas_validasi_satuan3_reference()
    ]


def _save_siinas_validasi_ratio_override(no_barang, rasio_2_barang, rasio_3_barang, username=""):
    _ensure_siinas_validasi_ratio_override_table()
    con = connect_dashboard_db()
    cur = con.cursor()
    conflict_target = "(no_barang)" if DASHBOARD_DB_KIND == "postgres" else "(no_barang)"
    excluded_prefix = "EXCLUDED" if DASHBOARD_DB_KIND == "postgres" else "excluded"
    cur.execute(f"""
        INSERT INTO siinas_validasi_ratio_overrides (
            no_barang, rasio_2_barang, rasio_3_barang, updated_at, updated_by
        ) VALUES (?, ?, ?, CURRENT_TIMESTAMP, ?)
        ON CONFLICT {conflict_target} DO UPDATE SET
            rasio_2_barang = {excluded_prefix}.rasio_2_barang,
            rasio_3_barang = {excluded_prefix}.rasio_3_barang,
            updated_at = CURRENT_TIMESTAMP,
            updated_by = {excluded_prefix}.updated_by
    """, (no_barang, rasio_2_barang, rasio_3_barang, username or ""))
    con.commit()
    con.close()


def _siinas_validasi_satuan3_ratio_map():
    return {
        str(row.get("no_barang") or "").strip(): float(row.get("rasio_3_barang") or 0)
        for row in _get_siinas_validasi_satuan3_rows()
        if str(row.get("no_barang") or "").strip()
        and _siinas_normalize_unit(row.get("unit_3")) == _SIINAS_REQUIRED_SATUAN3_UNIT
        and float(row.get("rasio_3_barang") or 0) > 0
    }


def _get_siinas_validasi_satuan3(search="", offset=0, limit=50):
    rows = _get_siinas_validasi_satuan3_rows()

    term = str(search or "").strip().lower()
    if term:
        rows = [
            row for row in rows
            if term in str(row.get("no_barang", "")).lower()
            or term in str(row.get("deskripsi_persediaan", "")).lower()
            or term in str(row.get("unit_1", "")).lower()
            or term in str(row.get("unit_2", "")).lower()
            or term in str(row.get("unit_3", "")).lower()
        ]

    total = len(rows)
    page_rows = rows[offset:offset + limit] if limit else rows
    summary = {
        "total": total,
    }
    return {
        "data": page_rows,
        "total": total,
        "summary": summary,
        "source": SIINAS_VALIDASI_SATUAN3_FILE.name,
    }


def _filter_siinas_referensi_rows(rows, search, keys):
    term = str(search or "").strip().lower()
    if not term:
        return rows
    return [
        row for row in rows
        if any(term in str(row.get(key, "")).lower() for key in keys)
    ]


def _siinas_normalize_country(value):
    return " ".join(str(value or "").strip().lower().replace(".", "").split())


def _siinas_country_code_map():
    data = _load_siinas_referensi()
    return {
        _siinas_normalize_country(row.get("negara_pemasok")): str(row.get("kode_negara") or "").strip()
        for row in data.get("negara", [])
        if _siinas_normalize_country(row.get("negara_pemasok")) and str(row.get("kode_negara") or "").strip()
    }


def _siinas_country_code(country):
    normalized = _siinas_normalize_country(country)
    if not normalized:
        return ""
    aliases = {
        "indonesia": "indonesia",
        "id": "indonesia",
        "ina": "indonesia",
        "indonesian": "indonesia",
        "local": "indonesia",
        "lokal": "indonesia",
    }
    code_map = _siinas_country_code_map()
    return code_map.get(normalized) or code_map.get(aliases.get(normalized, "")) or ""


def _siinas_supplier_detail(name, country):
    country_text = str(country or "").strip()
    return {
        "nama_pemasok": str(name or "").strip(),
        "negara_pemasok": country_text,
        "kode_negara": _siinas_country_code(country_text),
    }


def _siinas_resolve_supplier_details(cur, supplier_refs):
    refs = [str(ref or "").strip() for ref in supplier_refs if str(ref or "").strip()]
    if not refs or not _table_exists(cur, "PERSONDATA"):
        return {}

    person_columns = _get_table_columns(cur, "PERSONDATA")
    person_name_col = _match_column(person_columns, ("NAME", "PERSONNAME", "COMPANYNAME"))
    person_no_col = _match_column(person_columns, ("PERSONNO", "VENDORNO", "SUPPLIERNO", "CODE"))
    person_id_col = _match_column(person_columns, ("ID", "PERSONID", "VENDORID", "SUPPLIERID"))
    if not person_name_col:
        return {}

    detail_by_ref = {}
    country_expr = _siinas_person_country_expr(person_columns)
    for chunk in [refs[start:start + 300] for start in range(0, len(refs), 300)]:
        lookup_conditions = []
        lookup_params = []
        for column in (person_no_col, person_id_col, person_name_col):
            if column:
                lookup_conditions.append(
                    f"CAST(pd.{_identifier(column)} AS VARCHAR(255)) IN ({_build_in_clause(chunk)})"
                )
                lookup_params.extend(chunk)
        if not lookup_conditions:
            continue

        select_no = f"CAST(pd.{_identifier(person_no_col)} AS VARCHAR(255))" if person_no_col else "CAST(NULL AS VARCHAR(255))"
        select_id = f"CAST(pd.{_identifier(person_id_col)} AS VARCHAR(255))" if person_id_col else "CAST(NULL AS VARCHAR(255))"
        cur.execute(f"""
            SELECT {select_no}, {select_id}, pd.{_identifier(person_name_col)}, {country_expr}
            FROM PERSONDATA pd
            WHERE {' OR '.join(lookup_conditions)}
        """, lookup_params)
        for person_no, person_id, person_name, country in cur.fetchall():
            detail = _siinas_supplier_detail(person_name, country)
            for ref in (person_no, person_id, person_name):
                ref_text = str(ref or "").strip()
                if ref_text:
                    detail_by_ref[ref_text] = detail

    return detail_by_ref


def _siinas_resolve_latest_supplier_by_item(cur, item_nos):
    item_refs = sorted({str(item_no or "").strip() for item_no in item_nos if str(item_no or "").strip()})
    if not item_refs or not _table_exists(cur, "PERSONDATA"):
        return {}

    person_columns = _get_table_columns(cur, "PERSONDATA")
    person_name_col = _match_column(person_columns, ("NAME", "PERSONNAME", "COMPANYNAME"))
    person_id_col = _match_column(person_columns, ("ID", "PERSONID", "VENDORID", "SUPPLIERID"))
    if not person_name_col or not person_id_col:
        return {}

    country_expr = _siinas_person_country_expr(person_columns)
    select_person = f"pd.{_identifier(person_name_col)}, {country_expr}"
    join_person = f"LEFT JOIN PERSONDATA pd ON pd.{_identifier(person_id_col)} = src.VENDORID"
    detail_by_item = {}

    purchase_sources = []
    if _table_has_columns(cur, "APITMDET", ("ITEMNO", "APINVOICEID")) and _table_has_columns(cur, "APINV", ("APINVOICEID", "VENDORID", "INVOICEDATE")):
        purchase_sources.append((
            "ap",
            """
                SELECT det.ITEMNO, ai.VENDORID, ai.INVOICEDATE, ai.APINVOICEID
                FROM APITMDET det
                JOIN APINV ai ON ai.APINVOICEID = det.APINVOICEID
                WHERE det.ITEMNO IN ({placeholders})
                  AND ai.VENDORID IS NOT NULL
            """,
            "INVOICEDATE",
            "APINVOICEID",
        ))
    if _table_has_columns(cur, "PODET", ("ITEMNO", "POID")) and _table_has_columns(cur, "PO", ("POID", "VENDORID", "PODATE")):
        purchase_sources.append((
            "po",
            """
                SELECT det.ITEMNO, po.VENDORID, po.PODATE, po.POID
                FROM PODET det
                JOIN PO po ON po.POID = det.POID
                WHERE det.ITEMNO IN ({placeholders})
                  AND po.VENDORID IS NOT NULL
            """,
            "PODATE",
            "POID",
        ))

    for chunk in [item_refs[start:start + 300] for start in range(0, len(item_refs), 300)]:
        for _source, source_sql, date_col, id_col in purchase_sources:
            unresolved = [item_no for item_no in chunk if item_no not in detail_by_item]
            if not unresolved:
                break
            try:
                cur.execute(f"""
                    SELECT src.ITEMNO, {select_person}
                    FROM ({source_sql.format(placeholders=_build_in_clause(unresolved))}) src
                    {join_person}
                    ORDER BY src.ITEMNO, src.{date_col} DESC, src.{id_col} DESC
                """, unresolved)
                for item_no, person_name, country in cur.fetchall():
                    item_text = str(item_no or "").strip()
                    if item_text and item_text not in detail_by_item:
                        detail_by_item[item_text] = _siinas_supplier_detail(person_name, country)
            except Exception as supplier_error:
                print(f"Error resolve siinas latest supplier by item: {supplier_error}")

    return detail_by_item


@app.route("/api/siinas/referensi")
@jwt_required()
def api_siinas_referensi():
    if not check_permission("siinas"):
        return jsonify({"message": "Akses ditolak"}), 403

    search = request.args.get("search", "")
    data = _load_siinas_referensi()
    negara = _filter_siinas_referensi_rows(data["negara"], search, ("negara_pemasok", "kode_negara"))
    uraian = _filter_siinas_referensi_rows(data["uraian"], search, ("uraian", "kode"))

    return jsonify({
        "negara": negara,
        "uraian": uraian,
        "summary": {
            "negara_count": len(negara),
            "uraian_count": len(uraian),
        },
        "source": SIINAS_REFERENSI_FILE.name,
    })


@app.route("/api/siinas/validasi-material-satuan-3")
@jwt_required()
def api_siinas_validasi_material_satuan3():
    if not check_permission("siinas"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))
        return jsonify(_get_siinas_validasi_satuan3(search, offset, limit))
    except Exception as e:
        print(f"Error api_siinas_validasi_material_satuan3: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)}), 500


@app.route("/api/siinas/validasi-material-satuan-3/rasio", methods=["POST"])
@jwt_required()
def api_siinas_update_validasi_material_ratio():
    if not check_permission("siinas"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        payload = request.get_json(silent=True) or {}
        no_barang = str(payload.get("no_barang") or "").strip()
        if not no_barang:
            return jsonify({"message": "No. Barang wajib diisi"}), 400

        try:
            rasio_2_barang = float(payload.get("rasio_2_barang") or 0)
            rasio_3_barang = float(payload.get("rasio_3_barang") or 0)
        except (TypeError, ValueError):
            return jsonify({"message": "Rasio Barang harus berupa angka"}), 400

        if rasio_2_barang < 0:
            return jsonify({"message": "Rasio 2 Barang tidak boleh negatif"}), 400
        if rasio_3_barang <= 0:
            return jsonify({"message": "Rasio 3 Barang harus lebih besar dari 0"}), 400

        username = get_current_user().get("username", "")
        _save_siinas_validasi_ratio_override(
            no_barang,
            rasio_2_barang,
            rasio_3_barang,
            username,
        )
        log_activity(
            username=username,
            action="update",
            module="siinas",
            description="Update rasio data validasi material",
            metadata={
                "no_barang": no_barang,
                "rasio_2_barang": rasio_2_barang,
                "rasio_3_barang": rasio_3_barang,
            },
        )
        return jsonify({"message": "Rasio Barang berhasil diperbarui"})
    except Exception as e:
        print(f"Error api_siinas_update_validasi_material_ratio: {e}")
        return jsonify({"message": "Gagal memperbarui Rasio Barang", "error": str(e)}), 500


def _get_siinas_monitoring_report_full(
    search="", offset=0, limit=50, date_from="", date_to="", exact_code=None, exact_codes=None,
    stock_date_from="", stock_date_to="",
):
    """Ringkasan hasil produksi per tanggal GP dan Code Product."""
    validasi_satuan3_ratio_by_item = _siinas_validasi_satuan3_ratio_map()
    con = fdb.connect(**DB_CONFIG)
    cur = con.cursor()
    try:
        item_columns = _get_table_columns(cur, "ITEM")
        code_product_col = _siinas_pick_column(item_columns, ("CODEPRODUCT", "ITEMRESERVED1", "RESERVED1"))
        result_product_col = _siinas_pick_column(item_columns, ("ITEMRESERVED1", "RESERVED1"))
        result_export_product_col = _siinas_pick_column(item_columns, ("ITEMRESERVED6", "RESERVED6", "PRODUCT"))
        hs_code_col = _siinas_pick_column(item_columns, ("HSCODE", "HS_CODE", "ITEMRESERVED4", "RESERVED4"))
        kbli_col = _siinas_pick_column(item_columns, ("KBLI", "ITEMRESERVED5", "RESERVED5"))
        product_col = _siinas_pick_column(item_columns, ("PRODUCT", "ITEMRESERVED6", "RESERVED6"))
        unit2_col = _siinas_pick_column(item_columns, ("UNIT2", "ITEMUNIT2", "SECONDUNIT"))
        unit3_col = _siinas_pick_column(item_columns, ("UNIT3", "ITEMUNIT3", "THIRDUNIT"))
        ratio2_col = _siinas_pick_column(item_columns, ("RATIO2", "UNITRATIO2", "RATIOUNIT2"))
        ratio3_col = _siinas_pick_column(item_columns, ("RATIO3", "UNITRATIO3", "RATIOUNIT3"))
        inventory_type_col = _siinas_pick_column(item_columns, ("TIPEPERSEDIAAN", "INVENTORYTYPE", "ITEMTYPE"))
        account_col = _siinas_pick_column(item_columns, (
            "INVENTORYACCOUNT", "INVENTORYACCOUNTNO", "INVENTORYGLACCOUNT",
            "INVENTORYGLACCOUNTNO", "INVENTORYGLACCNT", "INVENTORYACCNT",
            "INVACCOUNT", "INVACCOUNTNO", "INVGLACCOUNT", "INVGLACCOUNTNO",
            "GLACCOUNT", "ACCOUNTNO", "ACCOUNTID", "INVENTORYACCOUNTID",
            "INVACCOUNTID", "GLACCOUNTID",
        ))
        supplier_col = _siinas_pick_column(item_columns, (
            "VENDORNAME", "SUPPLIERNAME", "PREFERREDVENDOR", "PREFEREDVENDOR",
            "PREFERREDVENDORID", "PREFEREDVENDORID", "PREFERREDVENDORNO", "PREFEREDVENDORNO",
            "PREFERREDVENDORCODE", "PREFEREDVENDORCODE", "PREFERREDVENDORSUPPLIER",
            "PREFERREDVENDORSUPPLIERID", "PREFERREDVENDORSUPPLIERNO",
            "PREFERREDSUPPLIER", "PREFEREDSUPPLIER", "PREFERREDSUPPLIERID",
            "PREFEREDSUPPLIERID", "PREFERREDSUPPLIERNO", "PREFEREDSUPPLIERNO",
            "PREFVENDORID", "PREFVENDORNO", "DEFAULTVENDORID", "DEFAULTVENDORNO",
            "PREFSUPPLIERID", "PREFSUPPLIERNO", "DEFAULTSUPPLIERID", "DEFAULTSUPPLIERNO",
            "VENDOR", "VENDORID", "VENDORNO", "SUPPLIER", "SUPPLIERID", "SUPPLIERNO",
            "PERSONID", "PERSONNO",
        ))

        material_account_name_expr = "NULL"
        material_account_joins = []
        if account_col and _table_exists(cur, "GLACCNT"):
            glaccnt_columns = _get_table_columns(cur, "GLACCNT")
            account_name_col = _match_column(glaccnt_columns, ("ACCOUNTNAME", "GLACCOUNTNAME", "NAME", "DESCRIPTION"))
            account_no_col = _match_column(glaccnt_columns, ("GLACCOUNT", "ACCOUNTNO", "GLACCOUNTNO", "CODE"))
            account_id_col = _match_column(glaccnt_columns, ("GLACCOUNTID", "ACCOUNTID", "ID"))
            if account_name_col and (account_no_col or account_id_col):
                join_col = account_id_col if account_col.upper().endswith("ID") and account_id_col else account_no_col
                material_account_name_expr = f"ga.{_identifier(account_name_col)}"
                material_account_joins.append(
                    "LEFT JOIN GLACCNT ga ON CAST(ga.%s AS VARCHAR(255)) = CAST(i.%s AS VARCHAR(255))"
                    % (_identifier(join_col), _identifier(account_col))
                )

        material_account_display_expr = f"""
            COALESCE(
                NULLIF(TRIM(CAST(({material_account_name_expr}) AS VARCHAR(255))), ''),
                CASE
                    WHEN NULLIF(TRIM(COALESCE(c.NAME, '')), '') IS NOT NULL
                    THEN 'Persediaan ' || TRIM(c.NAME)
                    ELSE ''
                END
            )
        """

        def item_expr(column, alias="i", fallback="NULL"):
            return f"{alias}.{_identifier(column)}" if column else fallback

        result_account_display_expr = material_account_display_expr.replace("c.NAME", "rc.NAME")
        conditions = [
            "prd.ITEMNO IS NOT NULL",
            "prd.WODETID IS NOT NULL",
            "UPPER(TRIM(COALESCE(rc.NAME, ''))) = 'BARANG JADI'",
        ]
        params = []
        if date_from:
            conditions.append("pr.RESULTDATE >= ?")
            params.append(date_from)
        if date_to:
            conditions.append("pr.RESULTDATE <= ?")
            params.append(date_to)
        normalized_exact_codes = [
            str(code or "").strip()
            for code in (exact_codes or [])
        ]
        if normalized_exact_codes:
            include_empty = "__EMPTY__" in normalized_exact_codes
            non_empty_codes = [code for code in normalized_exact_codes if code != "__EMPTY__"]
            exact_code_conditions = []
            if non_empty_codes:
                exact_code_conditions.append(
                    f"UPPER(TRIM(CAST({item_expr(code_product_col)} AS VARCHAR(255)))) "
                    f"IN ({_build_in_clause(non_empty_codes)})"
                )
                params.extend(code.upper() for code in non_empty_codes)
            if include_empty:
                exact_code_conditions.append(
                    f"COALESCE(TRIM(CAST({item_expr(code_product_col)} AS VARCHAR(255))), '') = ''"
                )
            conditions.append(f"({' OR '.join(exact_code_conditions)})")
        elif exact_code is not None:
            if exact_code == "__EMPTY__":
                conditions.append(f"COALESCE(TRIM(CAST({item_expr(code_product_col)} AS VARCHAR(255))), '') = ''")
            else:
                conditions.append(f"UPPER(TRIM(CAST({item_expr(code_product_col)} AS VARCHAR(255)))) = UPPER(?)")
                params.append(exact_code)
        elif search:
            conditions.append(f"LOWER(CAST({item_expr(code_product_col)} AS VARCHAR(255))) CONTAINING LOWER(?)")
            params.append(search)

        cur.execute(f"""
            SELECT
                pr.RESULTDATE,
                CAST({item_expr(code_product_col)} AS VARCHAR(255)),
                CAST({item_expr(kbli_col)} AS VARCHAR(255)),
                CAST({item_expr(result_product_col)} AS VARCHAR(255)),
                CAST({item_expr(result_export_product_col)} AS VARCHAR(255)),
                CAST(({result_account_display_expr}) AS VARCHAR(255)),
                CAST({item_expr(inventory_type_col, fallback="''")} AS VARCHAR(50)),
                CAST({item_expr(unit2_col)} AS VARCHAR(255)),
                {item_expr(ratio2_col, fallback='0')},
                CAST({item_expr(unit3_col)} AS VARCHAR(255)),
                {item_expr(ratio3_col, fallback='0')},
                prd.WODETID,
                COALESCE(prd.QUANTITY, 0),
                COALESCE(prd.COST, 0),
                pr.RESULTNO,
                pr.DESCRIPTION,
                prd.ITEMNO,
                prd.UNIT,
                prd.PORTION,
                i.ITEMDESCRIPTION,
                wo.WONO,
                wo.WODATE,
                wd.QUANTITY,
                wd.UNIT,
                wd.NOJOB,
                wd.JOBDESCRIPTION
            FROM PRODRESULT pr
            JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            LEFT JOIN ITEM i ON i.ITEMNO = prd.ITEMNO
            LEFT JOIN ITEMCATEGORY rc ON rc.CATEGORYID = i.CATEGORYID
            {' '.join(material_account_joins)}
            LEFT JOIN WODET wd ON wd.ID = prd.WODETID
            LEFT JOIN WO wo ON wo.ID = wd.WOID
            WHERE {' AND '.join(conditions)}
            ORDER BY pr.RESULTDATE, prd.ID
        """, params)

        grouped = {}
        all_wodet_ids = set()
        for row in cur.fetchall():
            (
                result_date, code_product, result_kbli, result_product, result_export_product,
                result_account, result_inventory_type,
                result_unit2, result_ratio2, result_unit3, result_ratio3,
                wodet_id, result_qty, result_unit_cost,
                result_no, result_description, result_item_no, result_unit,
                result_portion, result_item_name, work_order_no, work_order_date,
                work_order_qty, work_order_unit, job_no, job_description,
            ) = row
            date_text = str(result_date)[:10] if result_date else ""
            code_text = str(code_product or "").strip()
            key = (date_text, code_text)
            record = grouped.setdefault(key, {
                "tanggal_gp": date_text,
                "kode_kategori": code_text,
                "nilai_produksi_gp": 0.0,
                "kts_satuan_asli": 0.0,
                "kts_standar_kgm": 0.0,
                "nilai_produksi_kgm": 0.0,
                "nilai_produksi_asli": 0.0,
                "_wodet_ids": set(),
                "details": [],
            })
            qty = float(result_qty or 0)
            unit_cost = float(result_unit_cost or 0)
            record["kts_satuan_asli"] += qty
            record["nilai_produksi_gp"] += qty * unit_cost
            target_id = int(wodet_id or 0)
            if target_id:
                record["_wodet_ids"].add(target_id)
                all_wodet_ids.add(target_id)
            record["details"].append({
                "no_hasil": str(result_no or "").strip(),
                "tgl_hasil": date_text,
                "no_perintah_kerja": str(work_order_no or "").strip(),
                "tgl_perintah_kerja": str(work_order_date) if work_order_date else "",
                "wodet_id": target_id,
                "no_job": str(job_no or "").strip(),
                "deskripsi_gp": str(result_description or "").replace("\r\n", " ").replace("\n", " ").strip(),
                "job_description": str(job_description or "").replace("\r\n", " ").replace("\n", " ").strip(),
                "no_barang_hasil": str(result_item_no or "").strip(),
                "nama_barang_hasil": str(result_item_name or "").strip(),
                "kbli": str(result_kbli or "").strip(),
                "produk_barang_jadi": str(result_product or "").strip(),
                "produk_jadi_export": str(result_export_product or "").strip(),
                "kategori_export": str(result_product or "").strip(),
                "akun_persediaan_barang": str(result_account or "").strip(),
                "tipe_persediaan_barang": str(result_inventory_type or "").strip(),
                "unit_2": str(result_unit2 or "").strip(),
                "rasio_2_barang": float(result_ratio2 or 0),
                "unit_3": str(result_unit3 or "").strip(),
                "rasio_3_barang": float(result_ratio3 or 0),
                "qty_hasil": qty,
                "unit_hasil": str(result_unit or "").strip(),
                "unit_cost": unit_cost,
                "total_cost": qty * unit_cost,
                "portion": float(result_portion or 0),
                "qty_perintah_kerja": float(work_order_qty or 0),
                "unit_perintah_kerja": str(work_order_unit or "").strip(),
            })

        materials_by_wodet = {}
        wodet_ids = sorted(all_wodet_ids)
        for start in range(0, len(wodet_ids), 900):
            chunk = wodet_ids[start:start + 900]
            if not chunk:
                continue
            cur.execute(f"""
                SELECT
                    w.WODETID,
                    w.ITEMNO,
                    SUM(COALESCE(w.QUANTITY, 0)),
                    SUM(
                        CASE
                            WHEN COALESCE(w.COSTUNIT, 0) > 0
                            THEN COALESCE(w.QUANTITY, 0) * COALESCE(w.COSTUNIT, 0)
                            ELSE COALESCE(w.COST, 0)
                        END
                    ),
                    MAX(w.UNIT),
                    MAX(i.ITEMDESCRIPTION),
                    COALESCE((SELECT SUM(h.QUANTITY) FROM ITEMHIST h WHERE h.ITEMNO = w.ITEMNO), 0),
                    MAX({material_account_display_expr}),
                    MAX(CAST({item_expr(inventory_type_col, fallback="''")} AS VARCHAR(50))),
                    MAX(CAST({item_expr(hs_code_col, fallback="''")} AS VARCHAR(255))),
                    MAX(CAST({item_expr(kbli_col, fallback="''")} AS VARCHAR(255))),
                    MAX(CAST({item_expr(product_col, fallback="''")} AS VARCHAR(255))),
                    MAX(i.UNIT1),
                    MAX({item_expr(unit2_col)}),
                    MAX({item_expr(unit3_col)}),
                    MAX({item_expr(ratio2_col, fallback='0')}),
                    MAX({item_expr(ratio3_col, fallback='0')}),
                    MAX(CAST({item_expr(supplier_col, fallback="''")} AS VARCHAR(255)))
                FROM WODETMAT w
                LEFT JOIN ITEM i ON i.ITEMNO = w.ITEMNO
                LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
                {' '.join(material_account_joins)}
                WHERE w.WODETID IN ({_build_in_clause(chunk)})
                GROUP BY w.WODETID, w.ITEMNO
            """, chunk)
            for row in cur.fetchall():
                target_id = int(row[0] or 0)
                materials_by_wodet.setdefault(target_id, []).append({
                    "itemno": str(row[1] or "").strip(),
                    "qty": float(row[2] or 0),
                    "value": float(row[3] or 0),
                    "spk_value": float(row[3] or 0),
                    "unit": str(row[4] or "").strip(),
                    "description": str(row[5] or "").strip(),
                    "stok_akhir": float(row[6] or 0),
                    "akun_persediaan": str(row[7] or "").strip(),
                    "tipe_persediaan_barang": str(row[8] or "").strip(),
                    "hs_code": str(row[9] or "").strip(),
                    "kbli": str(row[10] or "").strip(),
                    "produk_jadi": str(row[11] or "").strip(),
                    "unit1": row[12],
                    "unit2": row[13],
                    "unit3": row[14],
                    "ratio2": float(row[15] or 0),
                    "ratio3": float(row[16] or 0),
                    "supplier_ref": str(row[17] or "").strip(),
                })

        material_item_nos = sorted({
            material.get("itemno")
            for materials in materials_by_wodet.values()
            for material in materials
            if material.get("itemno")
        })
        itemhist_resolvers, invoice_resolvers = _siinas_build_doc_resolvers(cur)
        fifo_cost_by_wodet_item = {}
        for start in range(0, len(wodet_ids), 900):
            chunk = wodet_ids[start:start + 900]
            if not chunk:
                continue
            cur.execute(f"""
                SELECT
                    release_rows.target_wodet_id,
                    release_rows.item_no,
                    source_hist.ITEMHISTID,
                    source_hist.INVOICEID,
                    source_hist.TXDATE,
                    source_hist.TXTYPE,
                    MAX(CAST(source_hist.DESCRIPTION AS VARCHAR(500))),
                    SUM(COALESCE(fifo_detail.QUANTITY, 0)),
                    COALESCE(NULLIF(source_hist.COST, 0), NULLIF(source_hist.NEWCOST, 0), 0)
                FROM (
                    SELECT md.WODETID AS target_wodet_id, md.ITEMNO AS item_no, md.ITEMHISTID AS outgoing_itemhist_id
                    FROM MATRLSDET md
                    WHERE md.WODETID IN ({_build_in_clause(chunk)})

                    UNION ALL

                    SELECT wm.WODETID AS target_wodet_id, md.ITEMNO AS item_no, md.ITEMHISTID AS outgoing_itemhist_id
                    FROM MATRLSDET md
                    JOIN WODETMAT wm ON wm.ID = md.WODETID
                    WHERE wm.WODETID IN ({_build_in_clause(chunk)})
                ) release_rows
                JOIN ITEMHIST_DETAIL2 fifo_detail ON fifo_detail.ITEMHISTID = release_rows.outgoing_itemhist_id
                JOIN ITEMHIST source_hist ON source_hist.ITEMHISTID = fifo_detail.FID
                GROUP BY
                    release_rows.target_wodet_id,
                    release_rows.item_no,
                    source_hist.ITEMHISTID,
                    source_hist.INVOICEID,
                    source_hist.TXDATE,
                    source_hist.TXTYPE,
                    source_hist.COST,
                    source_hist.NEWCOST
                ORDER BY source_hist.TXDATE, source_hist.ITEMHISTID
            """, chunk + chunk)
            fifo_rows = cur.fetchall()
            for target_wodet_id, item_no, source_hist_id, invoice_id, tx_date, tx_type, description, source_qty, source_unit_cost in fifo_rows:
                target_id = int(target_wodet_id or 0)
                item_text = str(item_no or "").strip()
                if not target_id or not item_text:
                    continue
                qty_value = float(source_qty or 0)
                unit_cost_value = float(source_unit_cost or 0)
                tx_type_text = str(tx_type or "").strip().upper()
                doc_no = _siinas_resolve_doc_no(
                    cur,
                    itemhist_resolvers,
                    invoice_resolvers,
                    source_hist_id,
                    invoice_id,
                    description,
                )
                summary = fifo_cost_by_wodet_item.setdefault(
                    (target_id, item_text),
                    {"qty": 0.0, "value": 0.0, "transactions": []},
                )
                summary["qty"] += qty_value
                summary["value"] += qty_value * unit_cost_value
                summary["transactions"].append({
                    "jenis_transaksi": "Pembelian" if tx_type_text == "P" else "Adjustment" if tx_type_text in {"A", "AD", "ADT", "ADJ", "AV"} else tx_type_text,
                    "no_transaksi": doc_no,
                    "tanggal": str(tx_date)[:10] if tx_date else "",
                    "qty": qty_value,
                    "harga_satuan": unit_cost_value,
                })

        for wodet_id, materials in materials_by_wodet.items():
            for material in materials:
                fifo_cost = fifo_cost_by_wodet_item.get((wodet_id, material.get("itemno")))
                if not fifo_cost or not fifo_cost.get("qty"):
                    material["referensi_harga"] = {}
                    continue
                transactions = fifo_cost.get("transactions") or []
                material["value"] = float(fifo_cost.get("value") or 0)
                material["referensi_harga"] = {
                    "jenis_transaksi": transactions[0].get("jenis_transaksi", "") if len(transactions) == 1 else "Beberapa transaksi",
                    "no_transaksi": transactions[0].get("no_transaksi", "") if len(transactions) == 1 else ", ".join(filter(None, (row.get("no_transaksi") for row in transactions))),
                    "tanggal": transactions[0].get("tanggal", "") if len(transactions) == 1 else "",
                    "harga_satuan": float(fifo_cost.get("value") or 0) / float(fifo_cost.get("qty") or 1),
                    "transactions": transactions,
                }

        result_dates = sorted({
            detail.get("tgl_hasil")
            for record in grouped.values()
            for detail in record.get("details") or []
            if detail.get("tgl_hasil")
        })
        stock_summary_by_item_date = {}
        purchase_origin_by_item_date = {}
        person_columns = _get_table_columns(cur, "PERSONDATA") if _table_exists(cur, "PERSONDATA") else []
        person_id_col = _match_column(person_columns, ("ID", "PERSONID", "VENDORID", "SUPPLIERID"))
        purchase_country_expr = _siinas_person_country_expr(person_columns) if person_columns else "''"
        can_resolve_purchase_origin = (
            person_id_col
            and _table_has_columns(cur, "APITMDET", ("ITEMNO", "APINVOICEID"))
            and _table_has_columns(cur, "APINV", ("APINVOICEID", "VENDORID", "INVOICEDATE"))
        )
        for stock_date in result_dates:
            if stock_date_to:
                period_end = stock_date_to
                period_start = stock_date_from or stock_date_to
            else:
                try:
                    parsed_stock_date = datetime.strptime(stock_date, "%Y-%m-%d").date()
                    period_start_date = parsed_stock_date.replace(day=1)
                    if period_start_date.month == 12:
                        next_month_date = period_start_date.replace(year=period_start_date.year + 1, month=1)
                    else:
                        next_month_date = period_start_date.replace(month=period_start_date.month + 1)
                    period_end_date = next_month_date - timedelta(days=1)
                    period_start = period_start_date.strftime("%Y-%m-%d")
                    period_end = period_end_date.strftime("%Y-%m-%d")
                except Exception:
                    period_start = stock_date
                    period_end = stock_date

            for start in range(0, len(material_item_nos), 900):
                item_chunk = material_item_nos[start:start + 900]
                if not item_chunk:
                    continue
                cur.execute(f"""
                    SELECT
                        h.ITEMNO,
                        SUM(CASE WHEN h.TXDATE < ? THEN COALESCE(h.QUANTITY, 0) ELSE 0 END),
                        SUM(CASE WHEN h.TXDATE <= ? AND COALESCE(h.QUANTITY, 0) > 0 THEN COALESCE(h.QUANTITY, 0) ELSE 0 END),
                        SUM(CASE WHEN h.TXDATE <= ? AND COALESCE(h.QUANTITY, 0) < 0 THEN -COALESCE(h.QUANTITY, 0) ELSE 0 END),
                        SUM(CASE WHEN h.TXDATE <= ? THEN COALESCE(h.QUANTITY, 0) ELSE 0 END)
                    FROM ITEMHIST h
                    WHERE h.ITEMNO IN ({_build_in_clause(item_chunk)})
                      AND h.TXDATE <= ?
                    GROUP BY h.ITEMNO
                """, [
                    period_start,
                    period_end,
                    period_end,
                    period_end,
                    *item_chunk,
                    period_end,
                ])
                for item_no, stock_awal, masuk, keluar, stock_akhir in cur.fetchall():
                    item_text = str(item_no or "").strip()
                    stock_summary_by_item_date[(item_text, stock_date)] = {
                        "stok_awal": float(stock_awal or 0),
                        "stok_masuk": float(masuk or 0),
                        "stok_keluar": float(keluar or 0),
                        "stok_akhir": float(stock_akhir or 0),
                        "periode_stock_awal": period_start,
                        "periode_stock_akhir": period_end,
                    }

                if can_resolve_purchase_origin:
                    cur.execute(f"""
                        SELECT
                            det.ITEMNO,
                            ai.APINVOICEID,
                            {purchase_country_expr},
                            SUM(COALESCE(det.QUANTITY, 0))
                        FROM APITMDET det
                        JOIN APINV ai ON ai.APINVOICEID = det.APINVOICEID
                        LEFT JOIN PERSONDATA pd ON pd.{_identifier(person_id_col)} = ai.VENDORID
                        WHERE det.ITEMNO IN ({_build_in_clause(item_chunk)})
                          AND ai.INVOICEDATE <= ?
                        GROUP BY det.ITEMNO, ai.APINVOICEID, {purchase_country_expr}
                    """, item_chunk + [period_end])
                    for purchase_item_no, _purchase_id, vendor_country, purchase_qty in cur.fetchall():
                        item_text = str(purchase_item_no or "").strip()
                        origin_summary = purchase_origin_by_item_date.setdefault(
                            (item_text, stock_date),
                            {"id": 0.0, "ln": 0.0},
                        )
                        normalized_country = _siinas_normalize_country(vendor_country)
                        if normalized_country in {"indonesia", "id", "ina", "indonesian", "local", "lokal"}:
                            origin_summary["id"] += float(purchase_qty or 0)
                        else:
                            origin_summary["ln"] += float(purchase_qty or 0)

                if _table_has_columns(cur, "ITADJDET", ("ITEMHISTID", "ITEMADJID", "ITEMNO")) and _table_has_columns(cur, "ITEMADJ", ("ITEMADJID", "ADJDATE")):
                    cur.execute(f"""
                        SELECT
                            det.ITEMNO,
                            SUM(COALESCE(h.QUANTITY, 0))
                        FROM ITADJDET det
                        JOIN ITEMADJ adj ON adj.ITEMADJID = det.ITEMADJID
                        JOIN ITEMHIST h ON h.ITEMHISTID = det.ITEMHISTID
                        WHERE det.ITEMNO IN ({_build_in_clause(item_chunk)})
                          AND adj.ADJDATE <= ?
                          AND COALESCE(h.QUANTITY, 0) > 0
                        GROUP BY det.ITEMNO
                    """, item_chunk + [period_end])
                    for adjustment_item_no, adjustment_qty in cur.fetchall():
                        item_text = str(adjustment_item_no or "").strip()
                        origin_summary = purchase_origin_by_item_date.setdefault(
                            (item_text, stock_date),
                            {"id": 0.0, "ln": 0.0},
                        )
                        origin_summary["id"] += float(adjustment_qty or 0)

        supplier_details = _siinas_resolve_supplier_details(
            cur,
            [material.get("supplier_ref") for materials in materials_by_wodet.values() for material in materials],
        )
        supplier_details_by_item = _siinas_resolve_latest_supplier_by_item(
            cur,
            [material.get("itemno") for materials in materials_by_wodet.values() for material in materials],
        )
        material_groups_by_wodet = {}
        for wodet_id, materials in materials_by_wodet.items():
            material_groups = material_groups_by_wodet.setdefault(
                wodet_id,
                {"material_non_kg": [], "material_kg": []},
            )
            for material in materials:
                supplier_detail = (
                    supplier_details.get(material.get("supplier_ref"), {})
                    or supplier_details_by_item.get(material.get("itemno"), {})
                )
                qty = material["qty"]
                value = material["value"]
                kg_qty = None
                kg_unit = ""
                easy_unit3 = _siinas_normalize_unit(material.get("unit3"))
                easy_ratio3 = float(material.get("ratio3") or 0)
                validation_ratio3 = round(
                    float(validasi_satuan3_ratio_by_item.get(material["itemno"]) or 0),
                    4,
                )
                if easy_unit3 == _SIINAS_REQUIRED_SATUAN3_UNIT and easy_ratio3 > 0:
                    conversion_ratio3 = easy_ratio3
                    conversion_source = "Easy Accounting"
                else:
                    conversion_ratio3 = validation_ratio3
                    conversion_source = "Data Validasi" if validation_ratio3 > 0 else ""
                if conversion_ratio3:
                    kg_qty = qty / conversion_ratio3
                    kg_unit = _SIINAS_REQUIRED_SATUAN3_UNIT

                material_detail = {
                    "no_barang": material["itemno"],
                    "nama_barang": material["description"],
                    "qty": qty,
                    "stok_akhir": material["stok_akhir"],
                    "unit": material["unit"] or str(material["unit1"] or "").strip(),
                    "nilai": value,
                    "nilai_spk": material["spk_value"],
                    "referensi_harga": material.get("referensi_harga") or {},
                    "akun_persediaan": material["akun_persediaan"],
                    "tipe_persediaan_barang": material["tipe_persediaan_barang"],
                    "nama_pemasok": supplier_detail.get("nama_pemasok", material.get("supplier_ref", "")),
                    "negara_pemasok": supplier_detail.get("negara_pemasok", ""),
                    "kode_negara": supplier_detail.get("kode_negara", ""),
                    "hs_code": material["hs_code"],
                    "kbli": material["kbli"],
                    "produk_jadi": material["produk_jadi"],
                    "unit1": str(material["unit1"] or "").strip(),
                    "unit2": str(material["unit2"] or "").strip(),
                    "unit3": str(material["unit3"] or "").strip(),
                    "kg_qty": kg_qty,
                    "kg_unit": kg_unit,
                    "rasio_3_validasi": conversion_ratio3 or 0,
                    "sumber_rasio_3": conversion_source,
                }
                if kg_qty is not None:
                    material_groups["material_kg"].append(material_detail)
                else:
                    material_groups["material_non_kg"].append(material_detail)

        for record in grouped.values():
            for wodet_id in record.pop("_wodet_ids"):
                groups = material_groups_by_wodet.get(wodet_id, {})
                for material_detail in groups.get("material_non_kg", []):
                    record["nilai_produksi_asli"] += float(material_detail.get("nilai") or 0)
                for material_detail in groups.get("material_kg", []):
                    value = float(material_detail.get("nilai") or 0)
                    record["nilai_produksi_asli"] += value
                    record["nilai_produksi_kgm"] += value
                    record["kts_standar_kgm"] += float(material_detail.get("kg_qty") or 0)

        for record in grouped.values():
            for detail in record.get("details") or []:
                groups = material_groups_by_wodet.get(detail.get("wodet_id"), {})
                stock_date = detail.get("tgl_hasil") or ""

                def with_stock_period(material_rows):
                    rows = []
                    for material_detail in material_rows:
                        material_row = dict(material_detail)
                        stock_summary = stock_summary_by_item_date.get(
                            (material_row.get("no_barang"), stock_date),
                            {},
                        )
                        purchase_origin = purchase_origin_by_item_date.get(
                            (material_row.get("no_barang"), stock_date),
                            {},
                        )
                        purchase_id = float(purchase_origin.get("id") or 0)
                        purchase_ln = float(purchase_origin.get("ln") or 0)
                        purchase_total = purchase_id + purchase_ln
                        material_row["stok_awal"] = float(stock_summary.get("stok_awal") or 0)
                        material_row["stok_masuk"] = float(stock_summary.get("stok_masuk") or 0)
                        material_row["stok_keluar"] = float(stock_summary.get("stok_keluar") or 0)
                        material_row["stok_akhir"] = float(stock_summary.get("stok_akhir") or 0)
                        material_row["tgl_stock_akhir"] = stock_summary.get("periode_stock_akhir") or stock_date
                        material_row["kuantitas_masuk_id"] = purchase_id
                        material_row["persentase_id"] = (purchase_id / purchase_total * 100) if purchase_total else 0
                        material_row["kuantitas_masuk_ln"] = purchase_ln
                        material_row["persentase_ln"] = (purchase_ln / purchase_total * 100) if purchase_total else 0
                        ratio = float(material_row.get("rasio_3_validasi") or 0)
                        unit = str(material_row.get("unit") or "").strip().upper()
                        if ratio:
                            material_row["stok_akhir_kgm"] = material_row["stok_akhir"] / ratio
                        elif unit in {"KG", "KGS", "KGM"}:
                            material_row["stok_akhir_kgm"] = material_row["stok_akhir"]
                        else:
                            material_row["stok_akhir_kgm"] = None
                        rows.append(material_row)
                    return rows

                detail["material_non_kg"] = with_stock_period(groups.get("material_non_kg", []))
                detail["material_kg"] = with_stock_period(groups.get("material_kg", []))

        date_rows = sorted(grouped.values(), key=lambda row: (row["kode_kategori"], row["tanggal_gp"]), reverse=True)
        for row in date_rows:
            row["detail_count"] = len(row.get("details") or [])

        category_grouped = {}
        for date_row in date_rows:
            code = str(date_row.get("kode_kategori") or "").strip()
            category = category_grouped.setdefault(code, {
                "kode_kategori": code,
                "tanggal_count": 0,
                "detail_count": 0,
                "nilai_produksi_gp": 0.0,
                "kts_satuan_asli": 0.0,
                "kts_standar_kgm": 0.0,
                "nilai_produksi_kgm": 0.0,
                "nilai_produksi_asli": 0.0,
                "dates": [],
            })
            category["dates"].append(date_row)
            category["tanggal_count"] += 1
            category["detail_count"] += int(date_row.get("detail_count") or 0)
            for key in (
                "nilai_produksi_gp", "kts_satuan_asli", "kts_standar_kgm",
                "nilai_produksi_kgm", "nilai_produksi_asli",
            ):
                category[key] += float(date_row.get(key) or 0)

        rows = sorted(
            category_grouped.values(),
            key=lambda row: (row["kode_kategori"] or "", row["nilai_produksi_gp"]),
            reverse=True,
        )
        summary = {
            key: sum(float(row.get(key) or 0) for row in rows)
            for key in (
                "nilai_produksi_gp", "kts_satuan_asli", "kts_standar_kgm",
                "nilai_produksi_kgm", "nilai_produksi_asli",
            )
        }
        total = len(rows)
        return {"data": rows[offset:offset + limit], "total": total, "summary": summary}
    finally:
        con.close()


def _get_siinas_monitoring_report(search="", offset=0, limit=50, date_from="", date_to=""):
    """Ringkasan Kode Kategori -> Tanggal Produksi dengan KGM dari Validasi Satuan 3."""
    validasi_satuan3_ratio_by_item = _siinas_validasi_satuan3_ratio_map()
    con = fdb.connect(**DB_CONFIG)
    cur = con.cursor()
    try:
        item_columns = _get_table_columns(cur, "ITEM")
        code_product_col = _siinas_pick_column(item_columns, ("CODEPRODUCT", "ITEMRESERVED1", "RESERVED1"))
        unit3_col = _siinas_pick_column(item_columns, ("UNIT3", "ITEMUNIT3", "THIRDUNIT"))
        ratio3_col = _siinas_pick_column(item_columns, ("RATIO3", "UNITRATIO3", "RATIOUNIT3"))

        def item_expr(column, alias="i", fallback="NULL"):
            return f"{alias}.{_identifier(column)}" if column else fallback

        code_expr = f"COALESCE(TRIM(CAST({item_expr(code_product_col)} AS VARCHAR(255))), '')"
        conditions = [
            "prd.ITEMNO IS NOT NULL",
            "prd.WODETID IS NOT NULL",
            "UPPER(TRIM(COALESCE(rc.NAME, ''))) = 'BARANG JADI'",
        ]
        params = []
        if date_from:
            conditions.append("pr.RESULTDATE >= ?")
            params.append(date_from)
        if date_to:
            conditions.append("pr.RESULTDATE <= ?")
            params.append(date_to)
        if search:
            conditions.append(f"LOWER(CAST({item_expr(code_product_col)} AS VARCHAR(255))) CONTAINING LOWER(?)")
            params.append(search)

        cur.execute(f"""
            SELECT
                pr.RESULTDATE,
                {code_expr},
                prd.WODETID,
                COALESCE(prd.QUANTITY, 0),
                COALESCE(prd.COST, 0)
            FROM PRODRESULT pr
            JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            LEFT JOIN ITEM i ON i.ITEMNO = prd.ITEMNO
            LEFT JOIN ITEMCATEGORY rc ON rc.CATEGORYID = i.CATEGORYID
            WHERE {' AND '.join(conditions)}
            ORDER BY pr.RESULTDATE DESC, {code_expr}
        """, params)

        grouped = {}
        all_wodet_ids = set()
        for result_date, code_product, wodet_id, qty, unit_cost in cur.fetchall():
            date_text = str(result_date)[:10] if result_date else ""
            code_text = str(code_product or "").strip()
            key = (date_text, code_text)
            date_row = grouped.setdefault(key, {
                "tanggal_gp": date_text,
                "kode_kategori": code_text,
                "detail_count": 0,
                "nilai_produksi_gp": 0.0,
                "kts_satuan_asli": 0.0,
                "kts_standar_kgm": 0.0,
                "nilai_produksi_kgm": 0.0,
                "nilai_produksi_asli": 0.0,
                "details": [],
                "_wodet_ids": set(),
            })
            qty_value = float(qty or 0)
            cost_value = float(unit_cost or 0)
            date_row["detail_count"] += 1
            date_row["kts_satuan_asli"] += qty_value
            date_row["nilai_produksi_gp"] += qty_value * cost_value
            target_id = int(wodet_id or 0)
            if target_id:
                date_row["_wodet_ids"].add(target_id)
                all_wodet_ids.add(target_id)

        material_totals_by_wodet = {}
        wodet_ids = sorted(all_wodet_ids)
        for wodet_start in range(0, len(wodet_ids), 300):
            wodet_chunk = wodet_ids[wodet_start:wodet_start + 300]
            if not wodet_chunk:
                continue
            cur.execute(f"""
                SELECT
                    w.WODETID,
                    w.ITEMNO,
                    SUM(COALESCE(w.QUANTITY, 0)),
                    SUM(
                        CASE
                            WHEN COALESCE(w.COSTUNIT, 0) > 0
                            THEN COALESCE(w.QUANTITY, 0) * COALESCE(w.COSTUNIT, 0)
                            ELSE COALESCE(w.COST, 0)
                        END
                    ),
                    MAX(CAST({item_expr(unit3_col, alias="mi", fallback="''")} AS VARCHAR(50))),
                    MAX({item_expr(ratio3_col, alias="mi", fallback="0")})
                FROM WODETMAT w
                LEFT JOIN ITEM mi ON mi.ITEMNO = w.ITEMNO
                WHERE w.WODETID IN ({_build_in_clause(wodet_chunk)})
                GROUP BY w.WODETID, w.ITEMNO
            """, wodet_chunk)
            for material_wodet_id, item_no, material_qty, material_value, easy_unit3, easy_ratio3 in cur.fetchall():
                totals = material_totals_by_wodet.setdefault(
                    int(material_wodet_id or 0),
                    {"kts_standar_kgm": 0.0, "nilai_produksi_kgm": 0.0, "nilai_produksi_asli": 0.0},
                )
                value = float(material_value or 0)
                totals["nilai_produksi_asli"] += value
                item_text = str(item_no or "").strip()
                if _siinas_normalize_unit(easy_unit3) == _SIINAS_REQUIRED_SATUAN3_UNIT and float(easy_ratio3 or 0) > 0:
                    ratio3 = float(easy_ratio3 or 0)
                else:
                    ratio3 = round(
                        float(validasi_satuan3_ratio_by_item.get(item_text) or 0),
                        4,
                    )
                if ratio3:
                    totals["kts_standar_kgm"] += float(material_qty or 0) / ratio3
                    totals["nilai_produksi_kgm"] += value

        for date_row in grouped.values():
            for wodet_id in date_row.pop("_wodet_ids"):
                totals = material_totals_by_wodet.get(wodet_id, {})
                date_row["kts_standar_kgm"] += float(totals.get("kts_standar_kgm") or 0)
                date_row["nilai_produksi_kgm"] += float(totals.get("nilai_produksi_kgm") or 0)
                date_row["nilai_produksi_asli"] += float(totals.get("nilai_produksi_asli") or 0)

        category_grouped = {}
        for date_row in sorted(grouped.values(), key=lambda row: (row["kode_kategori"], row["tanggal_gp"]), reverse=True):
            code_text = str(date_row.get("kode_kategori") or "").strip()
            category = category_grouped.setdefault(code_text, {
                "kode_kategori": code_text,
                "tanggal_count": 0,
                "detail_count": 0,
                "nilai_produksi_gp": 0.0,
                "kts_satuan_asli": 0.0,
                "kts_standar_kgm": 0.0,
                "nilai_produksi_kgm": 0.0,
                "nilai_produksi_asli": 0.0,
                "dates": [],
            })
            category["dates"].append(date_row)
            category["tanggal_count"] += 1
            category["detail_count"] += date_row["detail_count"]
            for key in (
                "nilai_produksi_gp", "kts_satuan_asli", "kts_standar_kgm",
                "nilai_produksi_kgm", "nilai_produksi_asli",
            ):
                category[key] += float(date_row.get(key) or 0)

        rows = sorted(
            category_grouped.values(),
            key=lambda row: (row["kode_kategori"] or "", row["nilai_produksi_gp"]),
            reverse=True,
        )
        summary = {
            key: sum(float(row.get(key) or 0) for row in rows)
            for key in (
                "nilai_produksi_gp", "kts_satuan_asli", "kts_standar_kgm",
                "nilai_produksi_kgm", "nilai_produksi_asli",
            )
        }
        total = len(rows)
        return {"data": rows[offset:offset + limit], "total": total, "summary": summary}
    finally:
        con.close()


def _get_siinas_monitoring_details(kode_kategori="", tanggal_gp="", stock_date_from="", stock_date_to=""):
    if not stock_date_to:
        today = datetime.now().date()
        stock_date_to = today.strftime("%Y-%m-%d")
        stock_date_from = stock_date_from or today.replace(day=1).strftime("%Y-%m-%d")
    exact_code = "__EMPTY__" if not str(kode_kategori or "").strip() else str(kode_kategori or "").strip()
    result = _get_siinas_monitoring_report_full(
        offset=0,
        limit=100000,
        date_from=tanggal_gp,
        date_to=tanggal_gp,
        exact_code=exact_code,
        stock_date_from=stock_date_from,
        stock_date_to=stock_date_to,
    )
    for category in result.get("data") or []:
        for date_row in category.get("dates") or []:
            if date_row.get("tanggal_gp") == tanggal_gp:
                return {"data": date_row.get("details") or []}
    return {"data": []}


def _get_siinas_monitoring_export(kode_kategori=None, date_from="", date_to=""):
    selected_codes = [
        "__EMPTY__" if not str(code or "").strip() else str(code).strip()
        for code in (kode_kategori or [])
    ]
    if not selected_codes:
        return {"data": []}

    result = _get_siinas_monitoring_report_full(
        offset=0,
        limit=100000,
        date_from=date_from,
        date_to=date_to,
        exact_codes=selected_codes,
        stock_date_from=date_from,
        stock_date_to=date_to,
    )
    details = []
    for category in result.get("data") or []:
        for date_row in category.get("dates") or []:
            details.extend(date_row.get("details") or [])
    return {"data": details}


def _get_siinas_stock_in_transactions(item_no="", date_to=""):
    item_text = str(item_no or "").strip()
    if not item_text:
        return {"data": []}
    cutoff_date = date_to or datetime.now().strftime("%Y-%m-%d")
    con = fdb.connect(**DB_CONFIG)
    cur = con.cursor()
    try:
        itemhist_resolvers, invoice_resolvers = _siinas_build_doc_resolvers(cur)
        cur.execute("""
            SELECT
                h.ITEMHISTID,
                h.INVOICEID,
                h.TXDATE,
                h.TXTYPE,
                h.DESCRIPTION,
                h.QUANTITY
            FROM ITEMHIST h
            WHERE h.ITEMNO = ?
              AND h.TXDATE <= ?
              AND COALESCE(h.QUANTITY, 0) > 0
            ORDER BY h.TXDATE, h.ITEMHISTID
        """, [item_text, cutoff_date])
        rows = cur.fetchall()
        data = []
        for itemhist_id, invoice_id, tx_date, tx_type, description, quantity in rows:
            tx_type_text = str(tx_type or "").strip().upper()
            data.append({
                "itemhist_id": int(itemhist_id or 0),
                "tanggal": str(tx_date)[:10] if tx_date else "",
                "jenis_transaksi": "Pembelian" if tx_type_text == "P" else "Adjustment" if tx_type_text in {"A", "AD", "ADT", "ADJ", "AV"} else tx_type_text,
                "no_transaksi": _siinas_resolve_doc_no(
                    cur,
                    itemhist_resolvers,
                    invoice_resolvers,
                    itemhist_id,
                    invoice_id,
                    description,
                ),
                "qty": float(quantity or 0),
            })
        return {"data": data, "date_to": cutoff_date}
    finally:
        con.close()


def _get_siinas_stock_out_transactions(item_no="", date_to=""):
    item_text = str(item_no or "").strip()
    if not item_text:
        return {"data": []}
    cutoff_date = date_to or datetime.now().strftime("%Y-%m-%d")
    con = fdb.connect(**DB_CONFIG)
    cur = con.cursor()
    try:
        itemhist_resolvers, invoice_resolvers = _siinas_build_doc_resolvers(cur)
        cur.execute("""
            SELECT
                h.ITEMHISTID,
                h.INVOICEID,
                h.TXDATE,
                h.TXTYPE,
                h.DESCRIPTION,
                h.QUANTITY
            FROM ITEMHIST h
            WHERE h.ITEMNO = ?
              AND h.TXDATE <= ?
              AND COALESCE(h.QUANTITY, 0) < 0
            ORDER BY h.TXDATE, h.ITEMHISTID
        """, [item_text, cutoff_date])
        rows = cur.fetchall()
        data = []
        for itemhist_id, invoice_id, tx_date, tx_type, description, quantity in rows:
            tx_type_text = str(tx_type or "").strip().upper()
            doc_no = _siinas_resolve_doc_no(
                cur,
                itemhist_resolvers,
                invoice_resolvers,
                itemhist_id,
                invoice_id,
                description,
            )
            doc_upper = doc_no.upper()
            if "-SPM-" in doc_upper:
                transaction_type = "SPM"
            elif "-ADJ-" in doc_upper:
                transaction_type = "Adjustment"
            else:
                transaction_type = "Adjustment" if tx_type_text in {"A", "AD", "ADT", "ADJ", "AV"} else tx_type_text
            data.append({
                "itemhist_id": int(itemhist_id or 0),
                "tanggal": str(tx_date)[:10] if tx_date else "",
                "jenis_transaksi": transaction_type,
                "no_transaksi": doc_no,
                "qty": abs(float(quantity or 0)),
            })
        return {"data": data, "date_to": cutoff_date}
    finally:
        con.close()


def _get_siinas_purchase_transactions(item_no="", date_to="", origin=""):
    item_text = str(item_no or "").strip()
    origin_text = str(origin or "").strip().upper()
    if not item_text or origin_text not in {"ID", "LN"}:
        return {"data": []}
    cutoff_date = date_to or datetime.now().strftime("%Y-%m-%d")
    con = fdb.connect(**DB_CONFIG)
    cur = con.cursor()
    try:
        cur.execute("""
            SELECT
                ai.APINVOICEID,
                ai.INVOICENO,
                ai.INVOICEDATE,
                pd.NAME,
                pd.COUNTRY,
                SUM(COALESCE(det.QUANTITY, 0))
            FROM APITMDET det
            JOIN APINV ai ON ai.APINVOICEID = det.APINVOICEID
            LEFT JOIN PERSONDATA pd ON pd.ID = ai.VENDORID
            WHERE det.ITEMNO = ?
              AND ai.INVOICEDATE <= ?
            GROUP BY ai.APINVOICEID, ai.INVOICENO, ai.INVOICEDATE, pd.NAME, pd.COUNTRY
            ORDER BY ai.INVOICEDATE, ai.APINVOICEID
        """, [item_text, cutoff_date])
        data = []
        for invoice_id, invoice_no, invoice_date, vendor_name, vendor_country, quantity in cur.fetchall():
            normalized_country = _siinas_normalize_country(vendor_country)
            transaction_origin = "ID" if normalized_country in {"indonesia", "id", "ina", "indonesian", "local", "lokal"} else "LN"
            if transaction_origin != origin_text:
                continue
            data.append({
                "transaction_key": f"AP-{int(invoice_id or 0)}",
                "invoice_id": int(invoice_id or 0),
                "jenis_transaksi": "Pembelian",
                "no_transaksi": str(invoice_no or "").strip(),
                "tanggal": str(invoice_date)[:10] if invoice_date else "",
                "vendor": str(vendor_name or "").strip(),
                "negara": str(vendor_country or "").strip(),
                "qty": float(quantity or 0),
            })
        if origin_text == "ID":
            cur.execute("""
                SELECT
                    adj.ITEMADJID,
                    adj.ADJNO,
                    adj.ADJDATE,
                    SUM(COALESCE(h.QUANTITY, 0))
                FROM ITADJDET det
                JOIN ITEMADJ adj ON adj.ITEMADJID = det.ITEMADJID
                JOIN ITEMHIST h ON h.ITEMHISTID = det.ITEMHISTID
                WHERE det.ITEMNO = ?
                  AND adj.ADJDATE <= ?
                  AND COALESCE(h.QUANTITY, 0) > 0
                GROUP BY adj.ITEMADJID, adj.ADJNO, adj.ADJDATE
                ORDER BY adj.ADJDATE, adj.ITEMADJID
            """, [item_text, cutoff_date])
            for adjustment_id, adjustment_no, adjustment_date, adjustment_qty in cur.fetchall():
                data.append({
                    "transaction_key": f"ADJ-{int(adjustment_id or 0)}",
                    "invoice_id": int(adjustment_id or 0),
                    "jenis_transaksi": "Adjustment",
                    "no_transaksi": str(adjustment_no or "").strip(),
                    "tanggal": str(adjustment_date)[:10] if adjustment_date else "",
                    "vendor": "-",
                    "negara": "Indonesia",
                    "qty": float(adjustment_qty or 0),
                })
            data.sort(key=lambda row: (row.get("tanggal") or "", row.get("transaction_key") or ""))
        return {"data": data, "date_to": cutoff_date, "origin": origin_text}
    finally:
        con.close()


@app.route("/api/siinas/monitoring-report")
@jwt_required()
def api_siinas_monitoring_report():
    if not check_permission("siinas"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        return jsonify(_get_siinas_monitoring_report(
            search=request.args.get("search", ""),
            offset=int(request.args.get("offset", 0)),
            limit=min(max(int(request.args.get("limit", 50)), 1), 100000),
            date_from=request.args.get("date_from", ""),
            date_to=request.args.get("date_to", ""),
        ))
    except Exception as e:
        print(f"Error api_siinas_monitoring_report: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)}), 500


@app.route("/api/siinas/monitoring-report/details")
@jwt_required()
def api_siinas_monitoring_details():
    if not check_permission("siinas"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        return jsonify(_get_siinas_monitoring_details(
            kode_kategori=request.args.get("kode_kategori", ""),
            tanggal_gp=request.args.get("tanggal_gp", ""),
            stock_date_from=request.args.get("date_from", ""),
            stock_date_to=request.args.get("date_to", ""),
        ))
    except Exception as e:
        print(f"Error api_siinas_monitoring_details: {e}")
        return jsonify({"data": [], "error": str(e)}), 500


@app.route("/api/siinas/monitoring-report/export", methods=["POST"])
@jwt_required()
def api_siinas_monitoring_export():
    if not check_permission("siinas"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        payload = request.get_json(silent=True) or {}
        return jsonify(_get_siinas_monitoring_export(
            kode_kategori=payload.get("kode_kategori") or [],
            date_from=payload.get("date_from", ""),
            date_to=payload.get("date_to", ""),
        ))
    except Exception as e:
        print(f"Error api_siinas_monitoring_export: {e}")
        return jsonify({"data": [], "error": str(e)}), 500


@app.route("/api/siinas/monitoring-report/stock-in-transactions")
@jwt_required()
def api_siinas_stock_in_transactions():
    if not check_permission("siinas"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        return jsonify(_get_siinas_stock_in_transactions(
            item_no=request.args.get("item_no", ""),
            date_to=request.args.get("date_to", ""),
        ))
    except Exception as e:
        print(f"Error api_siinas_stock_in_transactions: {e}")
        return jsonify({"data": [], "error": str(e)}), 500


@app.route("/api/siinas/monitoring-report/stock-out-transactions")
@jwt_required()
def api_siinas_stock_out_transactions():
    if not check_permission("siinas"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        return jsonify(_get_siinas_stock_out_transactions(
            item_no=request.args.get("item_no", ""),
            date_to=request.args.get("date_to", ""),
        ))
    except Exception as e:
        print(f"Error api_siinas_stock_out_transactions: {e}")
        return jsonify({"data": [], "error": str(e)}), 500


@app.route("/api/siinas/monitoring-report/purchase-transactions")
@jwt_required()
def api_siinas_purchase_transactions():
    if not check_permission("siinas"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        return jsonify(_get_siinas_purchase_transactions(
            item_no=request.args.get("item_no", ""),
            date_to=request.args.get("date_to", ""),
            origin=request.args.get("origin", ""),
        ))
    except Exception as e:
        print(f"Error api_siinas_purchase_transactions: {e}")
        return jsonify({"data": [], "error": str(e)}), 500

@app.route("/api/dashboard-summary")
@jwt_required()
def api_dashboard_summary():
    if not check_permission("dashboard"):
        return jsonify({"message": "Akses ditolak"}), 403

    def one(cur, sql, params=None, default=0):
        cur.execute(sql, params or [])
        row = cur.fetchone()
        return row[0] if row and row[0] is not None else default

    def row_values(cur, sql, params, defaults):
        cur.execute(sql, params or [])
        row = cur.fetchone()
        if not row:
            return defaults
        return [
            row[i] if i < len(row) and row[i] is not None else defaults[i]
            for i in range(len(defaults))
        ]

    date_from = request.args.get("date_from") or datetime.now().replace(day=1).strftime("%Y-%m-%d")
    date_to = request.args.get("date_to") or datetime.now().strftime("%Y-%m-%d")
    include_accounting = str(request.args.get("include_accounting", "0")).lower() in {"1", "true", "yes"}
    period_filter = "{field} >= ? AND {field} <= ?"
    sales_amount_expr = """
        COALESCE(det.QUANTITY, 0)
        * COALESCE(det.UNITPRICE, 0)
        * (1 - COALESCE(CAST(NULLIF(TRIM(det.DISCPC), '') AS DOUBLE PRECISION), 0) / 100)
    """

    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        stock_summary = get_dashboard_stock_summary(cur)

        po_period = one(cur, f"""
            SELECT COUNT(*)
            FROM PO po
            WHERE {period_filter.format(field="po.PODATE")}
        """, [date_from, date_to])

        so_period = one(cur, f"""
            SELECT COUNT(*)
            FROM SO so
            WHERE {period_filter.format(field="so.SODATE")}
        """, [date_from, date_to])

        do_period = one(cur, f"""
            SELECT COUNT(DISTINCT ar.ARINVOICEID)
            FROM ARINV ar
            WHERE ar.DELIVERYORDER IS NOT NULL
              AND TRIM(ar.DELIVERYORDER) <> ''
              AND {period_filter.format(field="ar.INVOICEDATE")}
        """, [date_from, date_to])

        sales_amount_period = one(cur, f"""
            SELECT SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
        """, [date_from, date_to])

        current_from = datetime.strptime(date_from, "%Y-%m-%d").date()
        current_to = datetime.strptime(date_to, "%Y-%m-%d").date()
        period_days = max((current_to - current_from).days + 1, 1)
        prev_to = current_from - timedelta(days=1)
        prev_from = prev_to - timedelta(days=period_days - 1)
        first_this_month = current_from.replace(day=1)
        prev_month_to = first_this_month - timedelta(days=1)
        prev_month_from = prev_month_to.replace(day=1)
        prev_sales_amount = one(cur, f"""
            SELECT SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
        """, [prev_from.isoformat(), prev_to.isoformat()])
        target_sales_amount = one(cur, f"""
            SELECT SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
        """, [prev_month_from.isoformat(), prev_month_to.isoformat()])
        prev_so_count = one(cur, f"""
            SELECT COUNT(*)
            FROM SO so
            WHERE {period_filter.format(field="so.SODATE")}
        """, [prev_from.isoformat(), prev_to.isoformat()])

        line_closed_expr = _so_line_closed_expr(cur)
        so_where_sql, so_params = _so_where_clause("", date_from, date_to, "", line_closed_expr)

        cur.execute(f"""
            SELECT
                COUNT(*),
                SUM(CASE WHEN x.status_key = 'open' THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.status_key = 'process' THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.status_key = 'received' THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.status_key = 'closed' THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.has_do = 0 THEN 1 ELSE 0 END)
            FROM (
                SELECT
                    y.SOID,
                    y.has_do,
                    CASE
                        WHEN y.header_closed <> 0 THEN 'closed'
                        WHEN y.qty_order > 0 AND y.qty_shipped >= y.qty_order THEN 'received'
                        WHEN y.qty_shipped > 0 THEN 'process'
                        ELSE 'open'
                    END AS status_key
                FROM (
                    SELECT
                        so.SOID,
                        SUM(COALESCE(det.QUANTITY, 0)) AS qty_order,
                        SUM(COALESCE(det.QTYSHIPPED, 0)) AS qty_shipped,
                        MAX(COALESCE(so.CLOSED, 0)) AS header_closed,
                        CASE
                            WHEN EXISTS (
                                SELECT 1
                                FROM ARINV arx
                                JOIN ARINVDET adx ON adx.ARINVOICEID = arx.ARINVOICEID
                                WHERE adx.SOID = so.SOID
                                  AND arx.DELIVERYORDER IS NOT NULL
                                  AND TRIM(arx.DELIVERYORDER) <> ''
                            ) THEN 1
                            ELSE 0
                        END AS has_do
                    {_SO_FROM}
                    WHERE {so_where_sql}
                    GROUP BY so.SOID
                ) y
            ) x
        """, so_params)
        so_status_row = cur.fetchone() or [0, 0, 0, 0, 0, 0]

        on_time_do, linked_do = row_values(cur, f"""
            SELECT
                COUNT(DISTINCT CASE
                    WHEN so.ESTSHIPDATE IS NOT NULL
                     AND ar.INVOICEDATE <= so.ESTSHIPDATE
                    THEN ar.ARINVOICEID
                END),
                COUNT(DISTINCT ar.ARINVOICEID)
            FROM ARINV ar
            JOIN ARINVDET det ON det.ARINVOICEID = ar.ARINVOICEID
            JOIN SO so ON so.SOID = det.SOID
            WHERE ar.DELIVERYORDER IS NOT NULL
              AND TRIM(ar.DELIVERYORDER) <> ''
              AND {period_filter.format(field="ar.INVOICEDATE")}
        """, [date_from, date_to], [0, 0])
        on_time_delivery_pct = round((float(on_time_do or 0) / float(linked_do or 0) * 100), 1) if linked_do else 0

        cur.execute(f"""
            SELECT FIRST 3
                det.ITEMNO,
                MAX(COALESCE(NULLIF(TRIM(det.ITEMOVDESC), ''), i.ITEMDESCRIPTION)),
                SUM(COALESCE(det.QUANTITY, 0)),
                SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
            GROUP BY det.ITEMNO
            ORDER BY 4 DESC
        """, [date_from, date_to])
        top_products = [
            {
                "itemno": str(row[0] or "").strip(),
                "description": str(row[1] or "").strip(),
                "qty": float(row[2] or 0),
                "amount": float(row[3] or 0),
            }
            for row in cur.fetchall()
        ]

        cur.execute(f"""
            SELECT FIRST 3
                det.ITEMNO,
                MAX(COALESCE(NULLIF(TRIM(det.ITEMOVDESC), ''), i.ITEMDESCRIPTION)),
                COUNT(DISTINCT so.SOID),
                SUM(COALESCE(det.QUANTITY, 0)),
                SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
            GROUP BY det.ITEMNO
            ORDER BY 3 DESC, 5 DESC
        """, [date_from, date_to])
        top_products_by_qty = [
            {
                "itemno": str(row[0] or "").strip(),
                "description": str(row[1] or "").strip(),
                "so_count": int(row[2] or 0),
                "qty": float(row[3] or 0),
                "amount": float(row[4] or 0),
            }
            for row in cur.fetchall()
        ]

        cur.execute(f"""
            SELECT FIRST 3
                pd.PERSONNO,
                pd.NAME,
                COUNT(DISTINCT so.SOID),
                SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN PERSONDATA pd ON pd.ID = so.CUSTOMERID
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
            GROUP BY pd.PERSONNO, pd.NAME
            ORDER BY 4 DESC
        """, [date_from, date_to])
        top_customers = [
            {
                "customerno": str(row[0] or "").strip(),
                "name": str(row[1] or "").strip(),
                "so_count": int(row[2] or 0),
                "amount": float(row[3] or 0),
            }
            for row in cur.fetchall()
        ]

        cur.execute(f"""
            SELECT FIRST 3
                pd.PERSONNO,
                pd.NAME,
                COUNT(DISTINCT so.SOID),
                SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN PERSONDATA pd ON pd.ID = so.CUSTOMERID
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
            GROUP BY pd.PERSONNO, pd.NAME
            ORDER BY 3 DESC, 4 DESC
        """, [date_from, date_to])
        top_customers_by_count = [
            {
                "customerno": str(row[0] or "").strip(),
                "name": str(row[1] or "").strip(),
                "so_count": int(row[2] or 0),
                "amount": float(row[3] or 0),
            }
            for row in cur.fetchall()
        ]

        cur.execute(f"""
            SELECT FIRST 5
                COALESCE(NULLIF(TRIM(sm.FIRSTNAME || ' ' || sm.LASTNAME), ''), 'Tanpa Salesman'),
                SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN SALESMAN sm ON sm.SALESMANID = so.SALESMANID
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
            GROUP BY COALESCE(NULLIF(TRIM(sm.FIRSTNAME || ' ' || sm.LASTNAME), ''), 'Tanpa Salesman')
            ORDER BY 2 DESC
        """, [date_from, date_to])
        top_salesmen = [
            {"name": str(row[0] or "").strip(), "amount": float(row[1] or 0)}
            for row in cur.fetchall()
        ]

        def add_months(value, months):
            year = value.year + ((value.month - 1 + months) // 12)
            month = ((value.month - 1 + months) % 12) + 1
            day = min(value.day, 28)
            return value.replace(year=year, month=month, day=day)

        monthly_to = current_to
        monthly_from = add_months(monthly_to.replace(day=1), -11)
        month_labels = []
        cursor_month = monthly_from
        while cursor_month <= monthly_to.replace(day=1):
            month_labels.append(cursor_month)
            cursor_month = add_months(cursor_month, 1)

        cur.execute(f"""
            SELECT
                EXTRACT(YEAR FROM so.SODATE),
                EXTRACT(MONTH FROM so.SODATE),
                COUNT(DISTINCT so.SOID),
                SUM(COALESCE(det.QUANTITY, 0)),
                SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
            GROUP BY EXTRACT(YEAR FROM so.SODATE), EXTRACT(MONTH FROM so.SODATE)
            ORDER BY 1, 2
        """, [monthly_from.isoformat(), monthly_to.isoformat()])
        monthly_sales_map = {
            (int(row[0] or 0), int(row[1] or 0)): {
                "so_count": int(row[2] or 0),
                "qty": float(row[3] or 0),
                "amount": float(row[4] or 0),
            }
            for row in cur.fetchall()
        }
        monthly_sales_amount = []
        for month_date in month_labels:
            values = monthly_sales_map.get((month_date.year, month_date.month), {})
            monthly_sales_amount.append({
                "month": month_date.strftime("%Y-%m"),
                "label": month_date.strftime("%b %Y"),
                "so_count": int(values.get("so_count") or 0),
                "qty": float(values.get("qty") or 0),
                "amount": float(values.get("amount") or 0),
            })

        product_monthly_from = add_months(monthly_to.replace(day=1), -59)
        code_product_expr = _stock_code_product_expr(cur)
        code_product_group_expr = f"COALESCE(TRIM({code_product_expr}), '')"

        cur.execute(f"""
            SELECT FIRST 12000
                EXTRACT(YEAR FROM so.SODATE),
                EXTRACT(MONTH FROM so.SODATE),
                {code_product_group_expr},
                COUNT(DISTINCT det.ITEMNO),
                COUNT(DISTINCT so.SOID),
                SUM(COALESCE(det.QUANTITY, 0)),
                SUM({sales_amount_expr})
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
            WHERE det.ITEMNO IS NOT NULL
              AND {period_filter.format(field="so.SODATE")}
            GROUP BY EXTRACT(YEAR FROM so.SODATE), EXTRACT(MONTH FROM so.SODATE), {code_product_group_expr}
            ORDER BY 1 DESC, 2 DESC, 7 DESC
        """, [product_monthly_from.isoformat(), monthly_to.isoformat()])
        monthly_products_by_amount = [
            {
                "month": f"{int(row[0] or 0):04d}-{int(row[1] or 0):02d}",
                "label": datetime(int(row[0] or 1900), int(row[1] or 1), 1).strftime("%b %Y"),
                "code_product": str(row[2] or "").strip(),
                "code_product_key": str(row[2] or "").strip() or "__EMPTY__",
                "itemno": str(row[2] or "").strip() or "__EMPTY__",
                "description": str(row[2] or "").strip() or "(Code Product kosong)",
                "item_count": int(row[3] or 0),
                "so_count": int(row[4] or 0),
                "qty": float(row[5] or 0),
                "amount": float(row[6] or 0),
            }
            for row in cur.fetchall()
        ]

        cur.execute(f"""
            SELECT FIRST 5
                pd.NAME,
                COALESCE(
                    (SELECT FIRST 1 so1.SONO
                     FROM ARINV do2
                     JOIN ARINVDET det2 ON det2.ARINVOICEID = do2.ARINVOICEID
                     JOIN SO so1        ON so1.SOID = det2.SOID
                     WHERE do2.CUSTOMERID      = ar.CUSTOMERID
                       AND do2.PURCHASEORDERNO = ar.PURCHASEORDERNO
                       AND do2.DELIVERYORDER   = 1
                       AND do2.INVOICETYPE     = 1
                     ORDER BY do2.INVOICEDATE DESC),
                    ar.PURCHASEORDERNO
                ) AS NO_PESANAN,
                ar.OWING,
                ar.INVOICEDATE + COALESCE(term.NETDAYS, 0) AS DUE_DATE,
                CURRENT_DATE - (ar.INVOICEDATE + COALESCE(term.NETDAYS, 0)) AS OVERDUE_DAYS
            FROM ARINV ar
            LEFT JOIN PERSONDATA pd ON pd.ID = ar.CUSTOMERID
            LEFT JOIN TERMOPMT term ON term.TERMID = ar.TERMSID
            WHERE ar.GETFROMDO = 1
              AND ar.INVOICETYPE = 1
              AND (ar.ISDP IS NULL OR ar.ISDP = 0)
              AND COALESCE(ar.OWING, 0) > 0
            ORDER BY ar.INVOICEDATE + COALESCE(term.NETDAYS, 0), ar.OWING DESC
        """)
        outstanding_receivables = []
        for row in cur.fetchall():
            overdue_days = int(row[4] or 0)
            if overdue_days > 0:
                status_label = f"Jatuh tempo {overdue_days} hari"
                status = "overdue"
            elif overdue_days == 0:
                status_label = "Jatuh tempo hari ini"
                status = "today"
            else:
                status_label = f"{abs(overdue_days)} hari lagi"
                status = "upcoming"
            outstanding_receivables.append({
                "customer": str(row[0] or "").strip(),
                "no_pesanan": str(row[1] or "").strip(),
                "amount": float(row[2] or 0),
                "due_date": str(row[3]) if row[3] else "",
                "overdue_days": overdue_days,
                "status": status,
                "status_label": status_label,
            })

        cur.execute(f"""
            SELECT FIRST 5
                pd.NAME,
                COUNT(*),
                SUM(ar.OWING),
                MAX(CURRENT_DATE - (ar.INVOICEDATE + COALESCE(term.NETDAYS, 0)))
            FROM ARINV ar
            LEFT JOIN PERSONDATA pd ON pd.ID = ar.CUSTOMERID
            LEFT JOIN TERMOPMT term ON term.TERMID = ar.TERMSID
            WHERE ar.GETFROMDO = 1
              AND ar.INVOICETYPE = 1
              AND (ar.ISDP IS NULL OR ar.ISDP = 0)
              AND COALESCE(ar.OWING, 0) > 0
            GROUP BY pd.NAME
            ORDER BY 4 DESC, 3 DESC
        """)
        receivables_by_customer = []
        for row in cur.fetchall():
            oldest_days = int(row[3] or 0)
            if oldest_days > 365:
                urgency = "> 1 tahun"
            elif oldest_days > 30:
                urgency = "> 30 hari"
            elif oldest_days > 0:
                urgency = "< 30 hari"
            else:
                urgency = "belum tempo"
            receivables_by_customer.append({
                "customer": str(row[0] or "").strip(),
                "invoice_count": int(row[1] or 0),
                "amount": float(row[2] or 0),
                "oldest_days": oldest_days,
                "urgency": urgency,
            })

        invoice_period, invoice_amount_period = row_values(cur, f"""
            SELECT
                COUNT(*),
                SUM(COALESCE(ar.INVOICEAMOUNT, 0))
            FROM ARINV ar
            WHERE ar.GETFROMDO = 1
              AND ar.INVOICETYPE = 1
              AND (ar.ISDP IS NULL OR ar.ISDP = 0)
              AND {period_filter.format(field="ar.INVOICEDATE")}
        """, [date_from, date_to], [0, 0])

        spk_total_period, spk_finished_period, spk_active_period = row_values(cur, f"""
            SELECT
                COUNT(*),
                SUM(CASE WHEN x.spk_status = 2 THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.spk_status <> 2 THEN 1 ELSE 0 END)
            FROM (
                SELECT
                    w.ID,
                    MIN(COALESCE(det.STATUS, 0)) AS spk_status
                FROM WO w
                LEFT JOIN WODET det ON det.WOID = w.ID
                WHERE {period_filter.format(field="w.WODATE")}
                GROUP BY w.ID
            ) x
        """, [date_from, date_to], [0, 0, 0])

        spm_total_period, spm_done_period, spm_partial_period, spm_open_period = row_values(cur, f"""
            SELECT
                COUNT(*),
                SUM(CASE WHEN x.pct >= 100 THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.pct > 0 AND x.pct < 100 THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.pct <= 0 THEN 1 ELSE 0 END)
            FROM (
                SELECT
                    CASE
                        WHEN COALESCE(wdm.QUANTITY, 0) > 0
                            THEN (COALESCE(COALESCE(wdm.QTYTAKEN, det.QUANTITY), 0) / wdm.QUANTITY) * 100
                        ELSE 0
                    END AS pct
                FROM MATRLS m
                LEFT JOIN MATRLSDET det ON det.MATRLSID = m.ID
                LEFT JOIN WODETMAT wdm  ON wdm.ID = det.WODETID
                WHERE det.ITEMNO IS NOT NULL
                  AND {period_filter.format(field="m.RELEASEDATE")}
            ) x
        """, [date_from, date_to], [0, 0, 0, 0])

        gp_total_period, gp_done_period, gp_partial_period, gp_open_period = row_values(cur, f"""
            SELECT
                COUNT(*),
                SUM(CASE WHEN x.pct >= 100 THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.pct > 0 AND x.pct < 100 THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.pct <= 0 THEN 1 ELSE 0 END)
            FROM (
                SELECT
                    CASE
                        WHEN COALESCE(wd.QUANTITY, 0) > 0
                            THEN (COALESCE(prd.QUANTITY, 0) / wd.QUANTITY) * 100
                        WHEN COALESCE(prd.QUANTITY, 0) > 0
                            THEN 100
                        ELSE 0
                    END AS pct
                FROM PRODRESULT pr
                LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
                LEFT JOIN WODET wd          ON wd.ID = prd.WODETID
                WHERE prd.ITEMNO IS NOT NULL
                  AND {period_filter.format(field="pr.RESULTDATE")}
            ) x
        """, [date_from, date_to], [0, 0, 0, 0])

        hpp_rows = []
        aset_rows = []
        aset_total = 0
        if include_accounting:
            try:
                hpp_rows = _build_hpp_rows(cur, date_from, date_to, "")
            except Exception as hpp_error:
                print(f"Error dashboard hpp summary: {hpp_error}")
                hpp_rows = []

            try:
                aset_rows, aset_total, _ = _build_aset_rows(cur, "", date_from, date_to, 0, 99999)
            except Exception as aset_error:
                print(f"Error dashboard aset summary: {aset_error}")
                aset_rows, aset_total = [], 0

        con.close()

        def pct(done, total):
            return round((float(done or 0) / float(total or 0)) * 100, 1) if total else 0

        hpp_total = round(sum(row.get("hpp_total", 0) for row in hpp_rows), 2)
        nilai_jual = round(sum(row.get("nilai_jual", 0) for row in hpp_rows), 2)
        laba_rugi = round(sum(row.get("laba_rugi", 0) for row in hpp_rows), 2)
        margin_pct = round((laba_rugi / nilai_jual * 100) if nilai_jual else 0, 2)
        sales_amount_period = float(sales_amount_period or 0)
        prev_sales_amount = float(prev_sales_amount or 0)
        target_sales_amount = float(target_sales_amount or 0)
        sales_change_pct = round(((sales_amount_period - prev_sales_amount) / prev_sales_amount * 100), 2) if prev_sales_amount else (100 if sales_amount_period > 0 else 0)
        do_vs_so_pct = round((float(do_period or 0) / float(so_period or 0) * 100), 1) if so_period else 0
        target_achievement_pct = round((sales_amount_period / target_sales_amount * 100), 1) if target_sales_amount else 0
        avg_per_so = round((sales_amount_period / float(so_period or 0)), 2) if so_period else 0
        prev_avg_per_so = round((prev_sales_amount / float(prev_so_count or 0)), 2) if prev_so_count else 0
        avg_per_so_change_pct = round(((avg_per_so - prev_avg_per_so) / prev_avg_per_so * 100), 2) if prev_avg_per_so else (100 if avg_per_so > 0 else 0)

        return jsonify({
            "generated_at": datetime.now().isoformat(),
            "period": {
                "date_from": date_from,
                "date_to": date_to,
            },
            "stock": {
                "total": int(stock_summary.get("total") or 0),
                "kosong": int(stock_summary.get("kosong") or 0),
                "ada": int(stock_summary.get("ada") or 0),
                "total_items": int(stock_summary.get("total_items") or 0),
                "category_count": int(stock_summary.get("category_count") or 0),
                "categories": stock_summary.get("categories") or [],
                "standardized_items": int(stock_summary.get("standardized_items") or 0),
                "below_minimum_items": int(stock_summary.get("below_minimum_items") or 0),
                "minimum_configured_items": int(stock_summary.get("minimum_configured_items") or 0),
            },
            "purchasing": {
                "po_period": int(po_period or 0),
                "po_month": int(po_period or 0),
            },
            "sales": {
                "so_period": int(so_period or 0),
                "so_month": int(so_period or 0),
                "do_period": int(do_period or 0),
                "do_month": int(do_period or 0),
                "do_vs_so_pct": do_vs_so_pct,
                "sales_amount_period": sales_amount_period,
                "sales_amount_previous": prev_sales_amount,
                "sales_amount_change_pct": sales_change_pct,
                "sales_amount_direction": "up" if sales_change_pct >= 0 else "down",
                "target_sales_amount": target_sales_amount,
                "target_achievement_pct": target_achievement_pct,
                "target_remaining_amount": max(target_sales_amount - sales_amount_period, 0),
                "avg_per_so": avg_per_so,
                "avg_per_so_change_pct": avg_per_so_change_pct,
                "avg_per_so_direction": "up" if avg_per_so_change_pct >= 0 else "down",
                "pending_delivery_so": int(so_status_row[5] or 0),
                "on_time_delivery_pct": on_time_delivery_pct,
                "so_status": {
                    "total": int(so_status_row[0] or 0),
                    "open": int(so_status_row[1] or 0),
                    "process": int(so_status_row[2] or 0),
                    "received": int(so_status_row[3] or 0),
                    "closed": int(so_status_row[4] or 0),
                },
                "top_products": top_products,
                "top_products_by_amount": top_products,
                "top_products_by_qty": top_products_by_qty,
                "top_customers": top_customers,
                "top_customers_by_amount": top_customers,
                "top_customers_by_count": top_customers_by_count,
                "top_salesmen": top_salesmen,
                "monthly_sales_amount": monthly_sales_amount,
                "monthly_products_by_amount": monthly_products_by_amount,
                "outstanding_receivables": outstanding_receivables,
                "receivables_by_customer": receivables_by_customer,
                "invoice_period": int(invoice_period or 0),
                "invoice_month": int(invoice_period or 0),
                "invoice_amount_period": float(invoice_amount_period or 0),
                "invoice_amount_month": float(invoice_amount_period or 0),
            },
            "production": {
                "spk_total_month": int(spk_total_period or 0),
                "spk_finished_month": int(spk_finished_period or 0),
                "spk_active_month": int(spk_active_period or 0),
                "spk_progress_percent": pct(spk_finished_period, spk_total_period),
                "spm_total_month": int(spm_total_period or 0),
                "spm_done_month": int(spm_done_period or 0),
                "spm_partial_month": int(spm_partial_period or 0),
                "spm_open_month": int(spm_open_period or 0),
                "spm_progress_percent": pct(spm_done_period, spm_total_period),
                "gp_total_month": int(gp_total_period or 0),
                "gp_done_month": int(gp_done_period or 0),
                "gp_partial_month": int(gp_partial_period or 0),
                "gp_open_month": int(gp_open_period or 0),
                "gp_progress_percent": pct(gp_done_period, gp_total_period),
            },
            "accounting": {
                "hpp_total": hpp_total,
                "nilai_jual": nilai_jual,
                "laba_rugi": laba_rugi,
                "margin_pct": margin_pct,
                "profit_products": len([row for row in hpp_rows if row.get("laba_rugi", 0) > 0]),
                "loss_products": len([row for row in hpp_rows if row.get("laba_rugi", 0) < 0]),
                "asset_purchase_amount": round(sum(row.get("nilai_aktiva", 0) for row in aset_rows), 2),
                "asset_purchase_count": int(aset_total or 0),
            },
        })
    except Exception as e:
        print(f"Error api_dashboard_summary: {e}")
        return jsonify({"error": str(e)}), 500


# ─── RIWAYAT ─────────────────────────────────────────────────────────────────

@app.route("/api/riwayat")
@jwt_required()
def api_riwayat():
    if not check_permission("riwayat"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        offset = int(request.args.get("offset", 0))
        limit  = int(request.args.get("limit", 50))
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        if search:
            cur.execute("""
                SELECT FIRST ? SKIP ?
                    h.ITEMNO, i.ITEMDESCRIPTION, h.TXDATE,
                    h.TXTYPE, h.QUANTITY, h.DESCRIPTION, i.UNIT1
                FROM ITEMHIST h LEFT JOIN ITEM i ON i.ITEMNO = h.ITEMNO
                WHERE h.TXDATE = CURRENT_DATE
                AND (LOWER(h.ITEMNO) CONTAINING LOWER(?) OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?))
                ORDER BY h.TXDATE DESC, h.ITEMHISTID DESC
            """, (limit, offset, search, search))
        else:
            cur.execute("""
                SELECT FIRST ? SKIP ?
                    h.ITEMNO, i.ITEMDESCRIPTION, h.TXDATE,
                    h.TXTYPE, h.QUANTITY, h.DESCRIPTION, i.UNIT1
                FROM ITEMHIST h LEFT JOIN ITEM i ON i.ITEMNO = h.ITEMNO
                WHERE h.TXDATE = CURRENT_DATE
                ORDER BY h.TXDATE DESC, h.ITEMHISTID DESC
            """, (limit, offset))
        rows = cur.fetchall()
        cur2 = con.cursor()
        cur2.execute("SELECT COUNT(*) FROM ITEMHIST WHERE TXDATE = CURRENT_DATE")
        today_count = int(cur2.fetchone()[0] or 0)
        con.close()
        TXTYPE_MAP = {
            'S': 'Penjualan', 'P': 'Pembelian', 'AV': 'Penyesuaian', 'A': 'Penyesuaian',
            'TR': 'Transfer', 'AD': 'Adjustment', 'R': 'Retur',
            'RP': 'Retur Pembelian', 'RS': 'Retur Penjualan',
            'WO': 'Work Order', 'FIN': 'Hasil Produksi', 'J': 'Job Order',
        }
        data = [{
            "itemno": str(r[0] or "").strip(), "description": str(r[1] or "").strip(),
            "txdate": str(r[2]) if r[2] else "",
            "txtype": TXTYPE_MAP.get(str(r[3] or "").strip(), str(r[3] or "").strip()),
            "quantity": float(r[4] or 0), "keterangan": str(r[5] or "").strip(),
            "unit": str(r[6] or "").strip(),
        } for r in rows]
        return jsonify({"data": filter_record_columns("riwayat", data), "today_count": today_count})
    except Exception as e:
        print(f"Error riwayat: {e}")
        return jsonify({"data": [], "today_count": 0})


@app.route("/api/riwayat/export")
@jwt_required()
def api_riwayat_export():
    if not check_permission("riwayat"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        params = []
        conditions = ["h.TXDATE = CURRENT_DATE"]
        if search:
            conditions.append("""(
                LOWER(h.ITEMNO) CONTAINING LOWER(?)
                OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
            )""")
            params += [search, search]
        where_sql = " AND ".join(conditions)
        cur.execute(f"""
            SELECT
                h.ITEMNO, i.ITEMDESCRIPTION, h.TXDATE,
                h.TXTYPE, h.QUANTITY, h.DESCRIPTION, i.UNIT1
            FROM ITEMHIST h
            LEFT JOIN ITEM i ON i.ITEMNO = h.ITEMNO
            WHERE {where_sql}
            ORDER BY h.TXDATE DESC, h.ITEMHISTID DESC
        """, params)
        rows = cur.fetchall()
        con.close()
        tx_type_map = {
            'S': 'Penjualan', 'P': 'Pembelian', 'AV': 'Penyesuaian', 'A': 'Penyesuaian',
            'TR': 'Transfer', 'AD': 'Adjustment', 'R': 'Retur',
            'RP': 'Retur Pembelian', 'RS': 'Retur Penjualan',
            'WO': 'Work Order', 'FIN': 'Hasil Produksi', 'J': 'Job Order',
        }
        data = [{
            "itemno": str(r[0] or "").strip(),
            "description": str(r[1] or "").strip(),
            "txdate": str(r[2]) if r[2] else "",
            "txtype": tx_type_map.get(str(r[3] or "").strip(), str(r[3] or "").strip()),
            "quantity": float(r[4] or 0),
            "keterangan": str(r[5] or "").strip(),
            "unit": str(r[6] or "").strip(),
        } for r in rows]
        data = filter_record_columns("riwayat", data)
        return jsonify({"data": data, "total_rows": len(data)})
    except Exception as e:
        print(f"Error api_riwayat_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


# ─── BARANG BARU ─────────────────────────────────────────────────────────────

max_itemid_at_start = None
new_items_lock = threading.Lock()

def init_baseline():
    global max_itemid_at_start
    try:
        max_logged = get_max_logged_itemid()
        if max_logged > 0:
            max_itemid_at_start = max_logged
            print(f"Baseline ITEMID dari log: {max_itemid_at_start}")
            return

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        cur.execute("SELECT MAX(ITEMID) FROM ITEM")
        row = cur.fetchone()
        con.close()
        max_itemid_at_start = int(row[0] or 0)
        print(f"Baseline ITEMID awal: {max_itemid_at_start}")
    except Exception as e:
        print(f"Error init_baseline: {e}")

def check_new_items():
    global max_itemid_at_start
    if max_itemid_at_start is None:
        init_baseline()
    if max_itemid_at_start is None:
        return

    with new_items_lock:
        if max_itemid_at_start is None:
            return
        current_baseline = max_itemid_at_start

        try:
            con = fdb.connect(**DB_CONFIG)
            cur = con.cursor()
            cur.execute("""
                SELECT ITEMID, ITEMNO, ITEMDESCRIPTION, ITEMDESCRIPTION2, UNIT1, TIPEPERSEDIAAN
                FROM ITEM WHERE ITEMID > ? ORDER BY ITEMID ASC
            """, (current_baseline,))
            rows = cur.fetchall()
            con.close()
            for row in rows:
                item_id = int(row[0] or 0)
                item = {
                    "itemid": item_id, "itemno": str(row[1] or "").strip(),
                    "description": str(row[2] or "").strip(), "description2": str(row[3] or "").strip(),
                    "unit": str(row[4] or "").strip(), "type": str(row[5] or "").strip(),
                    "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
                save_barang_baru(item)
                max_itemid_at_start = max(max_itemid_at_start, item_id)
                print(f"Barang baru: {row[1]}")
        except Exception as e:
            print(f"Error check_new_items: {e}")

@app.route("/api/barang-baru")
@jwt_required()
def api_barang_baru():
    if not check_permission("barang-baru"):
        return jsonify({"message": "Akses ditolak"}), 403
    check_new_items()
    date_from = request.args.get("date_from", "")
    date_to   = request.args.get("date_to", "")
    data = get_barang_baru_log(
        date_from=date_from if date_from else None,
        date_to=date_to if date_to else None
    )
    return jsonify({"data": filter_record_columns("barang-baru", data), "count": len(data)})


# ─── PEMBELIAN ────────────────────────────────────────────────────────────────

# ─── DAFTAR PERMINTAAN ───────────────────────────────────────────────────────
# Tambahkan endpoint ini ke server.py sebelum background_sync()
# Tabel: REQUISITION + REQUISITIONDET + ITEM
# Status: Menunggu / Sudah Dipesan / Sudah Diterima

def _pemasok_currency_join_and_expr(cur):
    if not _table_exists(cur, "CURRENCY"):
        return "", "CAST(pd.CURRENCYID AS VARCHAR(30))"
    columns = set(_get_table_columns(cur, "CURRENCY"))
    id_col = _match_column(columns, ("CURRENCYID", "ID"))
    code_col = _match_column(columns, ("CURRENCYNAME", "CURRENCYNO", "NAME", "CODE", "SYMBOL"))
    if not id_col or not code_col:
        return "", "CAST(pd.CURRENCYID AS VARCHAR(30))"
    return f"LEFT JOIN CURRENCY cy ON cy.{_identifier(id_col)} = pd.CURRENCYID", f"cy.{_identifier(code_col)}"


def _pemasok_where(search="", status=""):
    conditions = ["pd.PERSONTYPE = 1"]
    params = []
    if search:
        conditions.append("""(
            LOWER(pd.PERSONNO) CONTAINING LOWER(?)
            OR LOWER(pd.NAME) CONTAINING LOWER(?)
            OR LOWER(pd.ADDRESSLINE1) CONTAINING LOWER(?)
            OR LOWER(pd.ADDRESSLINE2) CONTAINING LOWER(?)
            OR LOWER(pd.CITY) CONTAINING LOWER(?)
            OR LOWER(pd.STATEPROV) CONTAINING LOWER(?)
            OR LOWER(pd.COUNTRY) CONTAINING LOWER(?)
            OR LOWER(pd.CONTACT) CONTAINING LOWER(?)
            OR LOWER(pd.PHONE) CONTAINING LOWER(?)
            OR LOWER(pd.FAX) CONTAINING LOWER(?)
            OR LOWER(pd.EMAIL) CONTAINING LOWER(?)
            OR LOWER(pd.WEBPAGE) CONTAINING LOWER(?)
        )""")
        params += [search] * 12
    if status == "aktif":
        conditions.append("COALESCE(pd.SUSPENDED, 0) = 0")
    elif status == "nonaktif":
        conditions.append("COALESCE(pd.SUSPENDED, 0) <> 0")
    return " AND ".join(conditions), params


def _pemasok_rows(rows):
    return [{
        "id": int(row[0] or 0),
        "no_pemasok": str(row[1] or "").strip(),
        "nama_pemasok": str(row[2] or "").strip(),
        "alamat_1": str(row[3] or "").strip(),
        "alamat_2": str(row[4] or "").strip(),
        "kota": str(row[5] or "").strip(),
        "provinsi": str(row[6] or "").strip(),
        "kode_pos": str(row[7] or "").strip(),
        "negara": str(row[8] or "").strip(),
        "kontak": str(row[9] or "").strip(),
        "telp": str(row[10] or "").strip(),
        "fax": str(row[11] or "").strip(),
        "email": str(row[12] or "").strip(),
        "website": str(row[13] or "").strip(),
        "saldo": float(row[14] or 0),
        "credit_limit": float(row[15] or 0),
        "mata_uang": str(row[16] or "").strip() or "IDR",
        "catatan": str(row[17] or "").strip(),
        "dihentikan": "Ya" if int(row[18] or 0) else "Tidak",
    } for row in rows]


def _fetch_pemasok(search="", status="", offset=0, limit=50, include_total=False):
    con = fdb.connect(**DB_CONFIG)
    cur = con.cursor()
    currency_join, currency_expr = _pemasok_currency_join_and_expr(cur)
    where_sql, params = _pemasok_where(search, status)

    total = None
    summary = None
    if include_total:
        cur.execute(f"SELECT COUNT(*) FROM PERSONDATA pd WHERE {where_sql}", params)
        total = int(cur.fetchone()[0] or 0)
        cur.execute("""
            SELECT
                COUNT(*),
                SUM(CASE WHEN COALESCE(SUSPENDED, 0) = 0 THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(SUSPENDED, 0) <> 0 THEN 1 ELSE 0 END),
                SUM(COALESCE(BALANCE, 0))
            FROM PERSONDATA
            WHERE PERSONTYPE = 1
        """)
        row = cur.fetchone() or [0, 0, 0, 0]
        summary = {
            "total": int(row[0] or 0),
            "aktif": int(row[1] or 0),
            "nonaktif": int(row[2] or 0),
            "saldo": float(row[3] or 0),
        }

    paging_sql = "FIRST ? SKIP ?" if limit else ""
    paging_params = [limit, offset] if limit else []
    cur.execute(f"""
        SELECT {paging_sql}
            pd.ID,
            pd.PERSONNO,
            pd.NAME,
            pd.ADDRESSLINE1,
            pd.ADDRESSLINE2,
            pd.CITY,
            pd.STATEPROV,
            pd.ZIPCODE,
            pd.COUNTRY,
            pd.CONTACT,
            pd.PHONE,
            pd.FAX,
            pd.EMAIL,
            pd.WEBPAGE,
            pd.BALANCE,
            pd.CREDITLIMIT,
            {currency_expr},
            pd.NOTES,
            pd.SUSPENDED
        FROM PERSONDATA pd
        {currency_join}
        WHERE {where_sql}
        ORDER BY pd.PERSONNO
    """, paging_params + params)
    rows = cur.fetchall()
    con.close()
    result = {"data": _pemasok_rows(rows)}
    if include_total:
        result["total"] = total
        result["summary"] = summary
    return result


@app.route("/api/pemasok")
@jwt_required()
def api_pemasok():
    if not check_permission("pembelian_pemasok"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        status = request.args.get("status", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))
        include_total = request.args.get("include_total", "0") == "1"
        result = _fetch_pemasok(search, status, offset, limit, include_total)
        data = filter_record_columns("pemasok", result.get("data", []))
        if include_total:
            return jsonify({"data": data, "total": result.get("total", 0), "summary": result.get("summary", {})})
        return jsonify(data)
    except Exception as e:
        print(f"Error api_pemasok: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)}), 500


@app.route("/api/pemasok/export")
@jwt_required()
def api_pemasok_export():
    if not check_permission("pembelian_pemasok"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        result = _fetch_pemasok(
            search=request.args.get("search", ""),
            status=request.args.get("status", ""),
            offset=0,
            limit=0,
            include_total=True,
        )
        return jsonify({
            "data": filter_record_columns("pemasok", result.get("data", [])),
            "total_rows": result.get("total", 0),
            "summary": result.get("summary", {}),
        })
    except Exception as e:
        print(f"Error api_pemasok_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "summary": {}, "error": str(e)}), 500


@app.route("/api/pemasok/<int:person_id>/suspended", methods=["POST"])
@jwt_required()
def api_pemasok_set_suspended(person_id):
    if not check_permission("pembelian_pemasok_edit"):
        return jsonify({"message": "Akses ditolak"}), 403
    payload = request.get_json(silent=True) or {}
    suspended = 1 if payload.get("suspended") else 0
    con = None
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        cur.execute("""
            SELECT ID, PERSONNO, NAME, SUSPENDED
            FROM PERSONDATA
            WHERE ID = ? AND PERSONTYPE = 1
        """, (person_id,))
        row = cur.fetchone()
        if not row:
            con.close()
            return jsonify({"message": "Pemasok tidak ditemukan"}), 404

        old_suspended = int(row[3] or 0)
        cur.execute("UPDATE PERSONDATA SET SUSPENDED = ? WHERE ID = ?", (suspended, person_id))
        con.commit()
        con.close()

        user = get_current_user()
        log_activity(
            username=user.get("username"),
            name=user.get("name"),
            role=user.get("role"),
            action="update",
            module="pemasok",
            description=f"{'Nonaktifkan' if suspended else 'Aktifkan'} pemasok {str(row[1] or '').strip()}",
            metadata={
                "id": person_id,
                "no_pemasok": str(row[1] or "").strip(),
                "nama_pemasok": str(row[2] or "").strip(),
                "old_suspended": old_suspended,
                "new_suspended": suspended,
            },
            ip_address=get_request_ip(),
            user_agent=request.headers.get("User-Agent"),
        )
        return jsonify({
            "message": "Status pemasok berhasil diubah",
            "id": person_id,
            "dihentikan": "Ya" if suspended else "Tidak",
        })
    except Exception as e:
        if con:
            try:
                con.rollback()
                con.close()
            except Exception:
                pass
        print(f"Error api_pemasok_set_suspended: {e}")
        return jsonify({"message": "Gagal mengubah status pemasok", "error": str(e)}), 500


def _fetch_permintaan_report_rows(cur, search="", date_from="", date_to="", status="", limit=None, offset=0):
    conditions = ["rd.ITEMNO IS NOT NULL"]
    params = []
    if search:
        conditions.append("""(
            LOWER(r.REQNO) CONTAINING LOWER(?) OR LOWER(r.DESCRIPTION) CONTAINING LOWER(?)
            OR LOWER(rd.ITEMNO) CONTAINING LOWER(?) OR LOWER(rd.ITEMOVDESC) CONTAINING LOWER(?)
            OR LOWER(po.PONO) CONTAINING LOWER(?) OR LOWER(v.NAME) CONTAINING LOWER(?)
        )""")
        params.extend([search] * 6)
    if date_from:
        conditions.append("r.REQDATE >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("r.REQDATE <= ?")
        params.append(date_to)
    if status == "menunggu":
        conditions.append("COALESCE(rd.QTYORDERED, 0) = 0 AND COALESCE(rd.QTYRECEIVED, 0) = 0 AND COALESCE(rd.CLOSED, 0) = 0")
    elif status == "dipesan":
        conditions.append("COALESCE(rd.QTYORDERED, 0) > 0 AND COALESCE(rd.QTYRECEIVED, 0) = 0")
    elif status == "diterima":
        conditions.append("COALESCE(rd.QTYRECEIVED, 0) > 0")
    where_sql = " AND ".join(conditions)
    select_sql = f"""
        SELECT {'FIRST ? SKIP ?' if limit is not None else ''}
            r.REQNO, r.REQDATE, rd.REQDATE, r.DESCRIPTION, rd.ITEMNO,
            COALESCE(NULLIF(TRIM(rd.ITEMOVDESC), ''), i.ITEMDESCRIPTION),
            rd.QUANTITY, rd.ITEMUNIT, rd.QTYORDERED, rd.QTYRECEIVED, rd.CLOSED,
            po.PONO, po.PODATE, pd.QUANTITY, pd.ITEMUNIT, v.NAME,
            pd.UNITPRICE, pd.ITEMDISCPC, po.EXPECTED, po.RATE, v.COUNTRY,
            cy.CURRENCYNAME, cy.CURRENCYSYMBOL, i.INVENTORYGLACCNT, ga.ACCOUNTNAME,
            po.CLOSED, pd.QTYRECV, received.TGL_DITERIMA, received.NO_BPB
        FROM REQUISITION r
        JOIN REQUISITIONDET rd ON rd.REQID = r.REQID
        LEFT JOIN ITEM i ON i.ITEMNO = rd.ITEMNO
        LEFT JOIN PODET pd ON pd.REQID = rd.REQID AND pd.REQSEQ = rd.SEQ
        LEFT JOIN PO po ON po.POID = pd.POID
        LEFT JOIN PERSONDATA v ON v.ID = po.VENDORID
        LEFT JOIN CURRENCY cy ON cy.CURRENCYID = v.CURRENCYID
        LEFT JOIN GLACCNT ga ON ga.GLACCOUNT = i.INVENTORYGLACCNT
        LEFT JOIN (
            SELECT det.POID, det.POSEQ, MAX(ih.TXDATE) AS TGL_DITERIMA,
                   LIST(DISTINCT ai.INVOICENO, ', ') AS NO_BPB
            FROM APITMDET det
            JOIN ITEMHIST ih ON ih.ITEMHISTID = det.ITEMHISTID AND ih.TXTYPE = 'P'
            JOIN APINV ai ON ai.APINVOICEID = det.APINVOICEID
            WHERE det.POID IS NOT NULL AND det.POSEQ IS NOT NULL
            GROUP BY det.POID, det.POSEQ
        ) received ON received.POID = pd.POID AND received.POSEQ = pd.SEQ
        WHERE {where_sql}
        ORDER BY r.REQDATE DESC, r.REQNO, rd.SEQ, po.PODATE, po.PONO
    """
    if limit is not None:
        cur.execute(select_sql, [limit, offset] + params)
    else:
        cur.execute(select_sql, params)

    data = []
    for row in cur.fetchall():
        qty_ordered = float(row[8] or 0)
        qty_received_pr = float(row[9] or 0)
        pr_closed = bool(row[10])
        po_qty = float(row[13] or 0) if row[13] is not None else None
        po_received = float(row[26] or 0)
        po_closed = bool(row[25])
        unit_price = float(row[16] or 0) if row[16] is not None else None
        try:
            discount = float(row[17] or 0)
        except (TypeError, ValueError):
            # Some Easy records store a non-numeric marker (for example "#41")
            # in ITEMDISCPC. Treat an invalid marker as no discount so export
            # can still include the PO line.
            discount = 0
        if pr_closed:
            status_pr = "Selesai"
        elif qty_received_pr > 0 and qty_ordered > 0 and qty_received_pr >= qty_ordered:
            status_pr = "Sudah Diterima"
        elif qty_ordered > 0:
            status_pr = "Sudah Dipesan"
        else:
            status_pr = "Menunggu"
        if not row[11]:
            status_po = ""
        elif po_qty is not None and po_qty > 0 and po_received >= po_qty:
            status_po = "Sudah Diterima"
        elif po_closed:
            status_po = "Selesai"
        elif po_received > 0:
            status_po = "Diterima Sebagian"
        else:
            status_po = "Menunggu"
        po_total = round(po_qty * unit_price * (1 - discount / 100), 2) if po_qty is not None and unit_price is not None else ""
        data.append({
            "no_permintaan": str(row[0] or "").strip(),
            "tgl_permintaan": str(row[1]) if row[1] else "",
            "deskripsi_pr": str(row[3] or "").strip(),
            "status_pr": status_pr,
            "no_barang": str(row[4] or "").strip(),
            "deskripsi_barang": str(row[5] or "").strip(),
            "qty": float(row[6] or 0),
            "unit": str(row[7] or "").strip(),
            "no_po": str(row[11] or "").strip(),
            "tgl_po": str(row[12]) if row[12] else "",
            "qty_po": po_qty if po_qty is not None else "",
            "unit_po": str(row[14] or "").strip(),
            "vendor": str(row[15] or "").strip(),
            "harga_satuan": unit_price if unit_price is not None else "",
            "total_pesanan": po_total,
            "status_po": status_po,
            "target_diterima": str(row[18]) if row[18] else "",
            "tgl_diterima": str(row[27]) if row[27] else "",
            "no_bpb": str(row[28] or "").strip(),
            "negara_pemasok": str(row[20] or "").strip(),
            "kurs": float(row[19]) if row[19] is not None else "",
            "mata_uang": str(row[21] or row[22] or "").strip(),
            "akun_persediaan": " - ".join(v for v in (str(row[23] or "").strip(), str(row[24] or "").strip()) if v),
            "tgl_target": str(row[2]) if row[2] else "",
            "deskripsi": str(row[3] or "").strip(),
            "qty_ordered": qty_ordered,
            "qty_received": qty_received_pr,
            "status": status_pr,
            "status_color": {"Sudah Diterima": "success", "Sudah Dipesan": "processing", "Menunggu": "warning", "Selesai": "default"}.get(status_pr, "default"),
        })
    return data


@app.route("/api/permintaan")
@jwt_required()
def api_permintaan():
    if not check_permission("pembelian"):
        return jsonify({"message": "Akses ditolak"}), 403
    con = None
    try:
        con = fdb.connect(**DB_CONFIG, charset="UTF8")
        data = _fetch_permintaan_report_rows(
            con.cursor(), request.args.get("search", ""), request.args.get("date_from", ""),
            request.args.get("date_to", ""), request.args.get("status", ""),
            max(1, min(int(request.args.get("limit", 50)), 500)), max(0, int(request.args.get("offset", 0))),
        )
        return jsonify({"data": filter_record_columns("permintaan", data), "total": len(data)})
    except Exception as e:
        print(f"Error api_permintaan: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)}), 500
    finally:
        if con:
            con.close()


@app.route("/api/permintaan/summary")
@jwt_required()
def api_permintaan_summary():
    if not check_permission("pembelian"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions   = ["rd.ITEMNO IS NOT NULL"]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(r.REQNO)         CONTAINING LOWER(?)
                OR LOWER(r.DESCRIPTION) CONTAINING LOWER(?)
                OR LOWER(rd.ITEMNO)    CONTAINING LOWER(?)
                OR LOWER(rd.ITEMOVDESC) CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search]

        if date_from:
            conditions.append("r.REQDATE >= ?")
            params_where.append(date_from)

        if date_to:
            conditions.append("r.REQDATE <= ?")
            params_where.append(date_to)

        where_sql = " AND ".join(conditions)
        cur.execute(f"""
            SELECT
                COUNT(*),
                SUM(CASE WHEN COALESCE(rd.QTYORDERED, 0) = 0 AND COALESCE(rd.QTYRECEIVED, 0) = 0 AND COALESCE(rd.CLOSED, 0) = 0 THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(rd.QTYORDERED, 0) > 0 AND COALESCE(rd.QTYRECEIVED, 0) = 0 THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(rd.QTYRECEIVED, 0) > 0 THEN 1 ELSE 0 END)
            FROM REQUISITION r
            LEFT JOIN REQUISITIONDET rd ON rd.REQID = r.REQID
            WHERE {where_sql}
        """, params_where)
        row = cur.fetchone()
        con.close()

        return jsonify({
            "total": int(row[0] or 0),
            "menunggu": int(row[1] or 0),
            "dipesan": int(row[2] or 0),
            "diterima": int(row[3] or 0),
        })

    except Exception as e:
        print(f"Error api_permintaan_summary: {e}")
        return jsonify({"total": 0, "menunggu": 0, "dipesan": 0, "diterima": 0, "error": str(e)})


@app.route("/api/permintaan/export")
@jwt_required()
def api_permintaan_export():
    if not check_permission("pembelian"):
        return jsonify({"message": "Akses ditolak"}), 403
    con = None
    try:
        con = fdb.connect(**DB_CONFIG, charset="UTF8")
        data = _fetch_permintaan_report_rows(
            con.cursor(), request.args.get("search", ""), request.args.get("date_from", ""),
            request.args.get("date_to", ""), request.args.get("status", ""),
        )
        return jsonify({"data": filter_record_columns("permintaan", data), "total_rows": len(data)})

    except Exception as e:
        print(f"Error api_permintaan_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)}), 500
    finally:
        if con:
            con.close()


@app.route("/api/spm/export")
@jwt_required()
def api_spm_export():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions   = ["det.ITEMNO IS NOT NULL"]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(m.RELEASENO)     CONTAINING LOWER(?)
                OR LOWER(wo.WONO)      CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO)   CONTAINING LOWER(?)
                OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
                OR LOWER(m.DESCRIPTION) CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search]

        if date_from:
            conditions.append("m.RELEASEDATE >= ?")
            params_where.append(date_from)

        if date_to:
            conditions.append("m.RELEASEDATE <= ?")
            params_where.append(date_to)

        pct_expr = """
            CASE
                WHEN COALESCE(wdm.QUANTITY, 0) > 0 THEN
                    CASE
                        WHEN wdm.QTYTAKEN IS NOT NULL THEN COALESCE(wdm.QTYTAKEN, 0) / wdm.QUANTITY
                        ELSE COALESCE(det.QUANTITY, 0) / wdm.QUANTITY
                    END
                ELSE 0
            END
        """
        if status == "selesai":
            conditions.append(f"({pct_expr}) >= 1")
        elif status == "sebagian":
            conditions.append(f"({pct_expr}) > 0 AND ({pct_expr}) < 1")
        elif status == "belum":
            conditions.append(f"({pct_expr}) <= 0")

        where_sql = " AND ".join(conditions)

        cur.execute(f"""
            SELECT
                m.RELEASENO,
                m.RELEASEDATE,
                wo.WONO,
                wo.WODATE,
                m.DESCRIPTION,
                det.ITEMNO,
                i.ITEMDESCRIPTION,
                det.UNIT,
                det.QUANTITY,
                wdm.QUANTITY,
                wdm.QTYTAKEN
            FROM MATRLS m
            LEFT JOIN WO wo          ON wo.ID        = m.WOID
            LEFT JOIN MATRLSDET det  ON det.MATRLSID = m.ID
            LEFT JOIN WODETMAT wdm   ON wdm.ID       = det.WODETID
            LEFT JOIN ITEM i         ON i.ITEMNO     = det.ITEMNO
            WHERE {where_sql}
            ORDER BY m.RELEASEDATE DESC, m.RELEASENO, det.ID
        """, params_where)

        rows = cur.fetchall()
        con.close()

        data = []
        for row in rows:
            qty_keluar = float(row[8] or 0)
            qty_plan = float(row[9] or 0)
            qty_taken = float(row[10] or 0)
            if qty_plan > 0:
                pct = round(((qty_taken if row[10] is not None else qty_keluar) / qty_plan) * 100, 1)
                pct = min(pct, 100.0)
            else:
                pct = 0.0
            if pct >= 100:
                row_status = "Selesai"
            elif pct > 0:
                row_status = "Sebagian"
            else:
                row_status = "Belum Keluar"
            data.append({
                "no_pengeluaran": str(row[0] or "").strip(),
                "tgl_pengeluaran": str(row[1]) if row[1] else "",
                "no_pk": str(row[2] or "").strip(),
                "tgl_pk": str(row[3]) if row[3] else "",
                "deskripsi": str(row[4] or "").strip(),
                "no_barang": str(row[5] or "").strip(),
                "deskripsi_barang": str(row[6] or "").strip(),
                "satuan": str(row[7] or "").strip(),
                "qty_keluar": qty_keluar,
                "qty_plan": qty_plan,
                "persentase": pct,
                "status": row_status,
            })

        data = filter_record_columns("spm", data)
        return jsonify({"data": data, "total_rows": len(data)})

    except Exception as e:
        print(f"Error api_spm_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})
    
    # ─── DAFTAR PENERIMAAN ───────────────────────────────────────────────────────
# Tabel: APINV + APITMDET + PERSONDATA + PO

@app.route("/api/penerimaan")
@jwt_required()
def api_penerimaan():
    if not check_permission("pembelian"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")
        offset    = int(request.args.get("offset", 0))
        limit     = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions   = ["1=1", "det.ITEMNO IS NOT NULL"]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(ai.INVOICENO)      CONTAINING LOWER(?)
                OR LOWER(ai.NOFORM)      CONTAINING LOWER(?)
                OR LOWER(pd.PERSONNO)    CONTAINING LOWER(?)
                OR LOWER(pd.NAME)        CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO)     CONTAINING LOWER(?)
                OR LOWER(det.ITEMOVDESC) CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search, search]

        if date_from:
            conditions.append("ai.INVOICEDATE >= ?")
            params_where.append(date_from)

        if date_to:
            conditions.append("ai.INVOICEDATE <= ?")
            params_where.append(date_to)

        where_sql = " AND ".join(conditions)

        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                ai.INVOICENO,
                ai.NOFORM,
                ai.INVOICEDATE,
                pd.PERSONNO,
                pd.NAME,
                ai.DESCRIPTION,
                det.ITEMNO,
                det.ITEMOVDESC,
                det.QUANTITY,
                det.ITEMUNIT,
                det.UNITPRICE,
                po.PONO,
                rq.REQNO
            FROM APINV ai
            LEFT JOIN PERSONDATA pd  ON pd.ID         = ai.VENDORID
            LEFT JOIN APITMDET det   ON det.APINVOICEID = ai.APINVOICEID
            LEFT JOIN PO po          ON po.POID        = det.POID
            LEFT JOIN PODET podet    ON podet.POID     = det.POID AND podet.SEQ = det.POSEQ
            LEFT JOIN REQUISITION rq ON rq.REQID       = podet.REQID
            WHERE {where_sql}
            ORDER BY ai.INVOICEDATE DESC, ai.INVOICENO, det.SEQ
        """, [limit, offset] + params_where)

        rows = cur.fetchall()
        con.close()

        data = []
        for row in rows:
            data.append({
                "no_penerimaan":    str(row[0] or "").strip(),
                "no_formulir":      str(row[1] or "").strip(),
                "tgl_penerimaan":   str(row[2]) if row[2] else "",
                "no_pemasok":       str(row[3] or "").strip(),
                "nama_pemasok":     str(row[4] or "").strip(),
                "deskripsi":        str(row[5] or "").strip(),
                "no_barang":        str(row[6] or "").strip(),
                "deskripsi_barang": str(row[7] or "").strip(),
                "qty":              float(row[8] or 0),
                "unit":             str(row[9] or "").strip(),
                "harga":            float(row[10] or 0),
                "no_pesanan":       str(row[11] or "").strip(),
                "no_permintaan":    str(row[12] or "").strip(),
            })

        return jsonify({"data": filter_record_columns("penerimaan", data), "total": len(data)})

    except Exception as e:
        print(f"Error api_penerimaan: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)})


@app.route("/api/penerimaan/export")
@jwt_required()
def api_penerimaan_export():
    if not check_permission("pembelian"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions   = ["det.ITEMNO IS NOT NULL"]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(ai.INVOICENO)      CONTAINING LOWER(?)
                OR LOWER(ai.NOFORM)      CONTAINING LOWER(?)
                OR LOWER(pd.PERSONNO)    CONTAINING LOWER(?)
                OR LOWER(pd.NAME)        CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO)     CONTAINING LOWER(?)
                OR LOWER(det.ITEMOVDESC) CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search, search]

        if date_from:
            conditions.append("ai.INVOICEDATE >= ?")
            params_where.append(date_from)

        if date_to:
            conditions.append("ai.INVOICEDATE <= ?")
            params_where.append(date_to)

        where_sql = " AND ".join(conditions)
        cur.execute(f"""
            SELECT
                ai.INVOICENO,
                ai.NOFORM,
                ai.INVOICEDATE,
                pd.PERSONNO,
                pd.NAME,
                ai.DESCRIPTION,
                det.ITEMNO,
                det.ITEMOVDESC,
                det.QUANTITY,
                det.ITEMUNIT,
                det.UNITPRICE,
                po.PONO,
                rq.REQNO
            FROM APINV ai
            LEFT JOIN PERSONDATA pd  ON pd.ID           = ai.VENDORID
            LEFT JOIN APITMDET det   ON det.APINVOICEID = ai.APINVOICEID
            LEFT JOIN PO po          ON po.POID         = det.POID
            LEFT JOIN PODET podet    ON podet.POID      = det.POID AND podet.SEQ = det.POSEQ
            LEFT JOIN REQUISITION rq ON rq.REQID        = podet.REQID
            WHERE {where_sql}
            ORDER BY ai.INVOICEDATE DESC, ai.INVOICENO, det.SEQ
        """, params_where)
        rows = cur.fetchall()
        con.close()

        data = []
        for row in rows:
            data.append({
                "no_penerimaan":    str(row[0] or "").strip(),
                "no_formulir":      str(row[1] or "").strip(),
                "tgl_penerimaan":   str(row[2]) if row[2] else "",
                "no_pemasok":       str(row[3] or "").strip(),
                "nama_pemasok":     str(row[4] or "").strip(),
                "deskripsi":        str(row[5] or "").strip(),
                "no_barang":        str(row[6] or "").strip(),
                "deskripsi_barang": str(row[7] or "").strip(),
                "qty":              float(row[8] or 0),
                "unit":             str(row[9] or "").strip(),
                "harga":            float(row[10] or 0),
                "no_pesanan":       str(row[11] or "").strip(),
                "no_permintaan":    str(row[12] or "").strip(),
            })

        return jsonify({"data": filter_record_columns("penerimaan", data), "total_rows": len(data)})

    except Exception as e:
        print(f"Error api_penerimaan_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/pembelian")
@jwt_required()
def api_pembelian():
    if not check_permission("pembelian"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")
        offset    = int(request.args.get("offset", 0))
        limit     = int(request.args.get("limit", 50))
        for name, value in (("date_from", date_from), ("date_to", date_to)):
            if value:
                try:
                    datetime.strptime(value, "%Y-%m-%d")
                except ValueError:
                    return jsonify({"data": [], "total": 0, "error": f"{name} harus format YYYY-MM-DD dan tanggal valid"}), 400
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        conditions   = ["1=1"]
        params_where = []
        if search:
            conditions.append("""(
                LOWER(po.PONO) CONTAINING LOWER(?) OR LOWER(pd.NAME) CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO) CONTAINING LOWER(?) OR LOWER(det.ITEMOVDESC) CONTAINING LOWER(?)
                OR LOWER(rq.REQNO) CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search]
        if date_from:
            conditions.append("po.PODATE >= ?"); params_where.append(date_from)
        if date_to:
            conditions.append("po.PODATE <= ?"); params_where.append(date_to)
        where_sql = " AND ".join(conditions)
        cur.execute(f"""
            SELECT COUNT(*)
            FROM PO po
            LEFT JOIN PERSONDATA pd ON pd.ID = po.VENDORID
            LEFT JOIN PODET det     ON det.POID = po.POID
            LEFT JOIN REQUISITION rq ON rq.REQID = det.REQID
            WHERE {where_sql}
        """, params_where)
        total = int(cur.fetchone()[0] or 0)
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                po.PONO, po.PODATE, po.EXPECTED,
                pd.PERSONNO, pd.NAME, po.DESCRIPTION,
                det.ITEMNO, det.ITEMOVDESC, det.QUANTITY,
                det.ITEMUNIT, det.UNITPRICE, det.ITEMDISCPC,
                det.TAXCODES, det.TAXABLEAMOUNT1, po.TAX1RATE,
                det.QUANTITY * det.UNITPRICE AS SUBTOTAL,
                rq.REQNO,
                rq.REQDATE
            FROM PO po
            LEFT JOIN PERSONDATA pd ON pd.ID = po.VENDORID
            LEFT JOIN PODET det     ON det.POID = po.POID
            LEFT JOIN REQUISITION rq ON rq.REQID = det.REQID
            WHERE {where_sql}
            ORDER BY po.PODATE DESC, po.PONO, det.SEQ
        """, [limit, offset] + params_where)
        rows = cur.fetchall()
        con.close()
        data = []
        for row in rows:
            qty = float(row[8] or 0); price = float(row[10] or 0)
            disc_pc = float(row[11] or 0); tax_rate = float(row[14] or 0)
            subtotal = qty * price * (1 - disc_pc / 100)
            ppn_amt  = subtotal * tax_rate / 100 if row[12] and row[12].strip() else 0
            data.append({
                "no_pembelian": str(row[0] or "").strip(), "tgl_pembelian": str(row[1]) if row[1] else "",
                "tgl_ekspetasi": str(row[2]) if row[2] else "",
                "no_permintaan": str(row[16] or "").strip(), "tgl_permintaan": str(row[17]) if row[17] else "",
                "no_pemasok": str(row[3] or "").strip(), "nama_pemasok": str(row[4] or "").strip(),
                "deskripsi": str(row[5] or "").strip(), "no_barang": str(row[6] or "").strip(),
                "deskripsi_barang": str(row[7] or "").strip(), "qty": qty,
                "uom": str(row[9] or "").strip(), "price": price, "disc_pct": disc_pc,
                "ppn_kode": str(row[12] or "").strip(), "ppn_rate": tax_rate,
                "ppn_amount": round(ppn_amt, 2), "amount": round(subtotal + ppn_amt, 2),
            })
        return jsonify({"data": filter_record_columns("pembelian", data), "total": total})
    except Exception as e:
        print(f"Error api_pembelian: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)})


# ─── PENJUALAN ───────────────────────────────────────────────────────────────
#
# Query menggabungkan:
#   ARINV      → header invoice penjualan (No Invoice, Tgl, Customer, PO No)
#   ARINVDET   → detail item (No Barang, Deskripsi, Qty, UoM, Price, Disc)
#   PERSONDATA → Nama Pelanggan (PERSONTYPE=1 = customer)
#
# Field output:
#   no_penjualan, tgl_penjualan, no_pelanggan, nama_pelanggan,
#   no_po, deskripsi, no_barang, deskripsi_barang,
#   qty, uom, price, ppn_rate, ppn_amount, amount

@app.route("/api/penjualan")
@jwt_required()
def api_penjualan():
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")
        offset    = int(request.args.get("offset", 0))
        limit     = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        # Filter utama berdasarkan debug data:
        # DELIVERYORDER = '0' → invoice asli (GTE-2026-xxxx)
        # DELIVERYORDER = '1' → dokumen pengiriman DO (GTE-DO-xxxx)
        # INVOICETYPE = 1     → faktur biasa
        # ISDP IS NULL/0      → bukan uang muka
        conditions = [
            "ar.DELIVERYORDER = '0'",
            "ar.INVOICETYPE = 1",
            "(ar.ISDP IS NULL OR ar.ISDP = 0)",
        ]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(ar.INVOICENO)          CONTAINING LOWER(?)
                OR LOWER(pd.PERSONNO)        CONTAINING LOWER(?)
                OR LOWER(pd.NAME)            CONTAINING LOWER(?)
                OR LOWER(ar.PURCHASEORDERNO) CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO)         CONTAINING LOWER(?)
                OR LOWER(det.ITEMOVDESC)     CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search, search]

        if date_from:
            conditions.append("ar.INVOICEDATE >= ?")
            params_where.append(date_from)

        if date_to:
            conditions.append("ar.INVOICEDATE <= ?")
            params_where.append(date_to)

        where_sql = " AND ".join(conditions)

        sql = f"""
            SELECT FIRST ? SKIP ?
                ar.INVOICENO,
                ar.INVOICEDATE,
                pd.PERSONNO,
                pd.NAME,
                ar.PURCHASEORDERNO,
                ar.DESCRIPTION,
                det.ITEMNO,
                det.ITEMOVDESC,
                det.QUANTITY,
                det.ITEMUNIT,
                det.UNITPRICE,
                det.ITEMDISCPC,
                det.TAXCODES,
                ar.TAX1RATE,
                det.TAXABLEAMOUNT1,
                det.QUANTITY * det.UNITPRICE AS SUBTOTAL
            FROM ARINV ar
            LEFT JOIN PERSONDATA pd  ON pd.ID = ar.CUSTOMERID
            LEFT JOIN ARINVDET det   ON det.ARINVOICEID = ar.ARINVOICEID
            WHERE {where_sql}
            ORDER BY ar.INVOICEDATE DESC, ar.INVOICENO, det.SEQ
        """

        cur.execute(sql, [limit, offset] + params_where)
        rows = cur.fetchall()
        con.close()

        data = []
        for row in rows:
            qty      = float(row[8] or 0)
            price    = float(row[10] or 0)
            disc_pc  = float(row[11] or 0)
            tax_rate = float(row[13] or 0)
            subtotal = qty * price * (1 - disc_pc / 100)
            ppn_amt  = subtotal * tax_rate / 100 if row[12] and row[12].strip() else 0

            data.append({
                "no_penjualan":    str(row[0] or "").strip(),
                "tgl_penjualan":   str(row[1]) if row[1] else "",
                "no_pelanggan":    str(row[2] or "").strip(),
                "nama_pelanggan":  str(row[3] or "").strip(),
                "no_po":           str(row[4] or "").strip(),
                "deskripsi":       str(row[5] or "").strip(),
                "no_barang":       str(row[6] or "").strip(),
                "deskripsi_barang": str(row[7] or "").strip(),
                "qty":             qty,
                "uom":             str(row[9] or "").strip(),
                "price":           price,
                "disc_pct":        disc_pc,
                "ppn_kode":        str(row[12] or "").strip(),
                "ppn_rate":        tax_rate,
                "ppn_amount":      round(ppn_amt, 2),
                "amount":          round(subtotal + ppn_amt, 2),
            })

        return jsonify({"data": filter_record_columns("penjualan", data), "total": len(data)})

    except Exception as e:
        print(f"Error api_penjualan: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)})


# ─── PENJUALAN SO (Sales Order) ──────────────────────────────────────────────
#
# Query menggabungkan:
#   SO         → header Sales Order (No SO, Tgl, Customer, PO No, Status)
#   SODET      → detail item (No Barang, Qty, QtyShipped, Price, Disc)
#   PERSONDATA → Nama Pelanggan
#   SALESMAN   → Nama Salesman
#   ITEM       → Deskripsi Barang
#
# Status SO per baris barang:
#   Menunggu: belum dikirim sama sekali
#   Diproses: dikirim sebagian
#   Diterima: sudah dikirim semua
#   Ditutup: tidak jadi kirim

def _so_line_closed_expr(cur):
    det_columns = set(_get_table_columns(cur, "SODET"))
    det_closed_col = _match_column(det_columns, ("CLOSED", "ISCLOSED", "CLOSE", "CANCELLED", "CANCELED"))
    if det_closed_col:
        return f"COALESCE(det.{_identifier(det_closed_col)}, 0)"
    return "COALESCE(so.CLOSED, 0)"


def _so_select_sql(line_closed_expr, code_product_expr):
    return f"""
        {_SO_SELECT},
        {line_closed_expr} AS LINE_CLOSED,
        {code_product_expr} AS CODE_PRODUCT,
        det.ITEMRESERVED10 AS NO_QTN
    """


def _so_where_clause(search, date_from, date_to, status, line_closed_expr="COALESCE(so.CLOSED, 0)"):
    """Buat WHERE clause + params untuk SO query."""
    conditions = ["det.ITEMNO IS NOT NULL"]
    params = []

    if search:
        conditions.append("""(
            LOWER(so.SONO)            CONTAINING LOWER(?)
            OR LOWER(pd.NAME)         CONTAINING LOWER(?)
            OR LOWER(so.PONO)         CONTAINING LOWER(?)
            OR LOWER(det.ITEMNO)      CONTAINING LOWER(?)
            OR LOWER(det.ITEMOVDESC)  CONTAINING LOWER(?)
        )""")
        params += [search, search, search, search, search]

    if date_from:
        conditions.append("so.SODATE >= ?")
        params.append(date_from)

    if date_to:
        conditions.append("so.SODATE <= ?")
        params.append(date_to)

    if status == "waiting":
        conditions.append(f"{line_closed_expr} = 0 AND COALESCE(det.QTYSHIPPED, 0) <= 0")
    elif status == "process":
        conditions.append(f"{line_closed_expr} = 0 AND COALESCE(det.QTYSHIPPED, 0) > 0 AND COALESCE(det.QTYSHIPPED, 0) < COALESCE(det.QUANTITY, 0)")
    elif status == "received":
        conditions.append("COALESCE(det.QUANTITY, 0) > 0 AND COALESCE(det.QTYSHIPPED, 0) >= COALESCE(det.QUANTITY, 0)")
    elif status == "closed":
        conditions.append(f"{line_closed_expr} <> 0 AND (COALESCE(det.QUANTITY, 0) <= 0 OR COALESCE(det.QTYSHIPPED, 0) < COALESCE(det.QUANTITY, 0))")

    return " AND ".join(conditions), params


def _build_so_rows(rows, delivery_map=None, spk_map=None):
    """Convert raw DB rows ke list dict untuk SO."""
    delivery_map = delivery_map or {}
    spk_map = spk_map or {}
    data = []
    for row in rows:
        qty           = float(row[9]  or 0)
        qty_shipped   = float(row[10] or 0)
        unit_price    = float(row[11] or 0)
        disc_pc       = float(row[12] or 0)
        tax_rate      = float(row[19] or 0)
        stok_tersedia = float(row[23] or 0)
        row_key = (int(row[24] or 0), str(row[8] or "").strip())
        delivery = delivery_map.get(row_key, {})
        spk = spk_map.get(row_key, {})
        line_closed = int(row[25] or 0) if len(row) > 25 else 0

        subtotal  = qty * unit_price * (1 - disc_pc / 100)
        gross_dpp = qty * unit_price
        discount_amount = gross_dpp * disc_pc / 100
        ppn_amt   = subtotal * tax_rate / 100 if tax_rate > 0 else 0
        sisa_kirim = max(qty - qty_shipped, 0)

        if qty > 0 and qty_shipped >= qty:
            status_label = "Diterima"
        elif line_closed:
            status_label = "Ditutup"
        elif qty_shipped > 0:
            status_label = "Diproses"
        else:
            status_label = "Menunggu"

        data.append({
            "no_so":            str(row[0]  or "").strip(),
            "tgl_so":           str(row[1])  if row[1]  else "",
            "tgl_estimasi":     str(row[2])  if row[2]  else "",
            "under":            "GTE",
            "no_pelanggan":     str(row[3]  or "").strip(),
            "nama_pelanggan":   str(row[4]  or "").strip(),
            "no_po_customer":   str(row[5]  or "").strip(),
            "no_qtn":           str(row[27] or "").strip(),
            "deskripsi_so":     str(row[6]  or "").strip(),
            "nama_salesman":    str(row[7]  or "").strip(),
            "no_barang":        str(row[8]  or "").strip(),
            "code_product":     str(row[26] or "").strip(),
            "deskripsi_barang": str(row[13] or "").strip(),
            "qty":              qty,
            "qty_shipped":      qty_shipped,
            "sisa_kirim":       sisa_kirim,
            "stok_tersedia":    stok_tersedia,
            "uom":              str(row[14] or "").strip(),
            "unit_price":       unit_price,
            "disc_pct":         disc_pc,
            "discount_amount":  round(discount_amount, 2),
            "discount_pct":     disc_pc,
            "gross_dpp":        round(gross_dpp, 2),
            "dpp_amount":       round(subtotal, 2),
            "ppn_rate":         tax_rate,
            "ppn_amount":       round(ppn_amt, 2),
            "subtotal":         round(subtotal, 2),
            "amount":           round(subtotal + ppn_amt, 2),
            "no_pengiriman":    delivery.get("no_pengiriman", ""),
            "tgl_pengiriman":   delivery.get("tgl_pengiriman", ""),
            "no_spk":           spk.get("no_spk", ""),
            "tgl_spk":          spk.get("tgl_spk", ""),
            "estimasi_spk":     spk.get("estimasi_spk", ""),
            "material_progress": spk.get("material_progress", 0),
            "total_mat_plan":   spk.get("total_mat_plan", 0),
            "total_mat_keluar": spk.get("total_mat_keluar", 0),
            "status":           status_label,
            "shipto":           str(row[15] or "").strip(),
            "glperiod":         int(row[16] or 0),
            "glyear":           int(row[17] or 0),
            "invamount":        float(row[18] or 0),
            "_status_debug": {
                "line_closed": line_closed,
                "qty": qty,
                "qty_shipped": qty_shipped,
            },
        })
    return data


_SO_SELECT = """
    so.SONO,
    so.SODATE,
    so.ESTSHIPDATE,
    pd.PERSONNO,
    pd.NAME,
    so.PONO,
    so.DESCRIPTION,
    COALESCE(sm.FIRSTNAME || ' ' || sm.LASTNAME, ''),
    det.ITEMNO,
    det.QUANTITY,
    det.QTYSHIPPED,
    det.UNITPRICE,
    det.DISCPC,
    COALESCE(det.ITEMOVDESC, i.ITEMDESCRIPTION),
    det.ITEMUNIT,
    so.SHIPTO1,
    so.GLPERIOD,
    so.GLYEAR,
    so.INVAMOUNT,
    so.TAX1RATE,
    so.APPROVED,
    so.CLOSED,
    so.PROCEED,
    COALESCE((SELECT SUM(h.QUANTITY) FROM ITEMHIST h WHERE h.ITEMNO = det.ITEMNO), 0),
    so.SOID
"""

_SO_FROM = """
    FROM SO so
    LEFT JOIN PERSONDATA pd  ON pd.ID = so.CUSTOMERID
    LEFT JOIN SALESMAN   sm  ON sm.SALESMANID = so.SALESMANID
    LEFT JOIN SODET      det ON det.SOID = so.SOID
    LEFT JOIN ITEM       i   ON i.ITEMNO = det.ITEMNO
"""


def _db_text_value(value):
    if value is None:
        return ""
    if hasattr(value, "read"):
        value = value.read()
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value or "").strip()


def _get_so_delivery_map(cur, rows):
    keys = []
    seen = set()
    for row in rows:
        soid = int(row[24] or 0)
        itemno = str(row[8] or "").strip()
        if not soid or not itemno:
            continue
        key = (soid, itemno)
        if key not in seen:
            seen.add(key)
            keys.append(key)

    if not keys:
        return {}

    pair_conditions = []
    params = []
    for soid, itemno in keys:
        pair_conditions.append("(ard.SOID = ? AND ard.ITEMNO = ?)")
        params.extend([soid, itemno])

    cur.execute(f"""
        SELECT
            ard.SOID,
            ard.ITEMNO,
            LIST(DISTINCT ar.INVOICENO, ', '),
            MAX(ar.INVOICEDATE)
        FROM ARINV ar
        LEFT JOIN ARINVDET ard ON ard.ARINVOICEID = ar.ARINVOICEID
        WHERE ar.DELIVERYORDER IS NOT NULL
          AND TRIM(ar.DELIVERYORDER) <> ''
          AND ({' OR '.join(pair_conditions)})
        GROUP BY ard.SOID, ard.ITEMNO
    """, params)

    delivery_map = {}
    for soid, itemno, no_pengiriman, tgl_pengiriman in cur.fetchall():
        delivery_map[(int(soid or 0), str(itemno or "").strip())] = {
            "no_pengiriman": _db_text_value(no_pengiriman),
            "tgl_pengiriman": str(tgl_pengiriman) if tgl_pengiriman else "",
        }
    return delivery_map


def _get_so_spk_map(cur, rows):
    keys = []
    seen = set()
    for row in rows:
        soid = int(row[24] or 0)
        itemno = str(row[8] or "").strip()
        if not soid or not itemno:
            continue
        key = (soid, itemno)
        if key not in seen:
            seen.add(key)
            keys.append(key)

    if not keys:
        return {}

    pair_conditions = []
    params = []
    for soid, itemno in keys:
        pair_conditions.append("(det.SOID = ? AND det.ITEMNO = ?)")
        params.extend([soid, itemno])

    cur.execute(f"""
        WITH
        matched_spk AS (
            SELECT
                det.SOID,
                det.ITEMNO,
                det.ID AS WODET_ID,
                w.WONO,
                w.WODATE,
                w.EXPECTEDDATE
            FROM WO w
            JOIN WODET det ON det.WOID = w.ID
            WHERE det.SOID IS NOT NULL
              AND det.ITEMNO IS NOT NULL
              AND ({' OR '.join(pair_conditions)})
        ),
        mat_agg AS (
            SELECT
                wdm.WODETID,
                SUM(wdm.QUANTITY) AS TOTAL_MAT_PLAN,
                SUM(COALESCE(wdm.QTYTAKEN, 0)) AS TOTAL_QTYTAKEN
            FROM WODETMAT wdm
            JOIN matched_spk ms ON ms.WODET_ID = wdm.WODETID
            GROUP BY wdm.WODETID
        ),
        release_by_material AS (
            SELECT
                wdm.WODETID,
                SUM(md.QUANTITY) AS TOTAL_MAT_KELUAR
            FROM WODETMAT wdm
            JOIN matched_spk ms ON ms.WODET_ID = wdm.WODETID
            JOIN MATRLSDET md ON md.WODETID = wdm.ID
            GROUP BY wdm.WODETID
        ),
        release_by_wodet AS (
            SELECT
                md.WODETID,
                SUM(md.QUANTITY) AS TOTAL_MAT_KELUAR
            FROM MATRLSDET md
            JOIN matched_spk ms ON ms.WODET_ID = md.WODETID
            GROUP BY md.WODETID
        ),
        progress_rows AS (
            SELECT
                ms.SOID,
                ms.ITEMNO,
                ms.WONO,
                ms.WODATE,
                ms.EXPECTEDDATE,
                COALESCE(ma.TOTAL_MAT_PLAN, 0) AS TOTAL_MAT_PLAN,
                COALESCE(
                    CASE
                        WHEN COALESCE(ma.TOTAL_QTYTAKEN, 0) >= COALESCE(rbm.TOTAL_MAT_KELUAR, rbw.TOTAL_MAT_KELUAR, 0)
                        THEN ma.TOTAL_QTYTAKEN
                        ELSE COALESCE(rbm.TOTAL_MAT_KELUAR, rbw.TOTAL_MAT_KELUAR, 0)
                    END,
                    0
                ) AS TOTAL_MAT_KELUAR
            FROM matched_spk ms
            LEFT JOIN mat_agg ma              ON ma.WODETID  = ms.WODET_ID
            LEFT JOIN release_by_material rbm ON rbm.WODETID = ms.WODET_ID
            LEFT JOIN release_by_wodet rbw    ON rbw.WODETID = ms.WODET_ID
        )
        SELECT
            SOID,
            ITEMNO,
            LIST(DISTINCT WONO, ', '),
            MIN(WODATE),
            MIN(EXPECTEDDATE),
            SUM(TOTAL_MAT_PLAN),
            SUM(TOTAL_MAT_KELUAR)
        FROM progress_rows
        GROUP BY SOID, ITEMNO
    """, params)

    spk_map = {}
    for soid, itemno, no_spk, tgl_spk, estimasi_spk, total_mat_plan, total_mat_keluar in cur.fetchall():
        total_mat_plan = float(total_mat_plan or 0)
        total_mat_keluar = float(total_mat_keluar or 0)
        material_progress = round(min((total_mat_keluar / total_mat_plan) * 100, 100.0), 1) if total_mat_plan > 0 else 0.0
        spk_map[(int(soid or 0), str(itemno or "").strip())] = {
            "no_spk": _db_text_value(no_spk),
            "tgl_spk": str(tgl_spk) if tgl_spk else "",
            "estimasi_spk": str(estimasi_spk) if estimasi_spk else "",
            "total_mat_plan": total_mat_plan,
            "total_mat_keluar": total_mat_keluar,
            "material_progress": material_progress,
        }
    return spk_map


@app.route("/api/penjualan-flow-summary")
@app.route("/api/penjualan/flow-summary")
@jwt_required()
def api_penjualan_flow_summary():
    """Ringkasan alur penjualan: jumlah dokumen SO, status SO, dan DO."""
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        search    = request.args.get("search", "")
        status    = request.args.get("status", "")

        if not date_from or not date_to:
            today = datetime.now().date()
            period = request.args.get("period", "month")
            start = today - timedelta(days=today.weekday()) if period == "week" else today.replace(day=1)
            date_from = date_from or start.isoformat()
            date_to = date_to or today.isoformat()

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        line_closed_expr = _so_line_closed_expr(cur)
        so_where_sql, so_params = _so_where_clause(search, date_from, date_to, status, line_closed_expr)

        cur.execute(f"""
            SELECT
                COUNT(*),
                SUM(CASE WHEN COALESCE(det.QUANTITY, 0) > 0 AND COALESCE(det.QTYSHIPPED, 0) >= COALESCE(det.QUANTITY, 0) THEN 1 ELSE 0 END),
                SUM(CASE WHEN {line_closed_expr} = 0 AND COALESCE(det.QTYSHIPPED, 0) > 0 AND COALESCE(det.QTYSHIPPED, 0) < COALESCE(det.QUANTITY, 0) THEN 1 ELSE 0 END),
                SUM(CASE WHEN {line_closed_expr} <> 0 AND (COALESCE(det.QUANTITY, 0) <= 0 OR COALESCE(det.QTYSHIPPED, 0) < COALESCE(det.QUANTITY, 0)) THEN 1 ELSE 0 END),
                SUM(CASE WHEN {line_closed_expr} = 0 AND COALESCE(det.QTYSHIPPED, 0) <= 0 THEN 1 ELSE 0 END),
                SUM(CASE WHEN {line_closed_expr} = 0 AND COALESCE(det.QUANTITY, 0) > COALESCE(det.QTYSHIPPED, 0) THEN 1 ELSE 0 END),
                SUM(COALESCE(det.QUANTITY, 0)),
                SUM(COALESCE(det.QTYSHIPPED, 0))
            {_SO_FROM}
            WHERE {so_where_sql}
        """, so_params)
        so_item_row = cur.fetchone() or [0, 0, 0, 0, 0, 0, 0, 0]

        cur.execute(f"""
            SELECT
                COUNT(*),
                SUM(CASE WHEN x.status_key = 'received' THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.status_key = 'process' THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.status_key = 'closed' THEN 1 ELSE 0 END),
                SUM(CASE WHEN x.status_key = 'waiting' THEN 1 ELSE 0 END),
                SUM(x.pending_delivery),
                SUM(x.qty_order),
                SUM(x.qty_shipped),
                SUM(x.sales_amount)
            FROM (
                SELECT
                    y.SOID,
                    y.qty_order,
                    y.qty_shipped,
                    y.sales_amount,
                    CASE
                        WHEN y.header_closed <> 0 THEN 'closed'
                        WHEN y.qty_order > 0 AND y.qty_shipped >= y.qty_order THEN 'received'
                        WHEN y.qty_shipped > 0 THEN 'process'
                        ELSE 'waiting'
                    END AS status_key,
                    CASE WHEN y.header_closed = 0 AND y.qty_order > y.qty_shipped THEN 1 ELSE 0 END AS pending_delivery
                FROM (
                    SELECT
                        so.SOID,
                        SUM(COALESCE(det.QUANTITY, 0)) AS qty_order,
                        SUM(COALESCE(det.QTYSHIPPED, 0)) AS qty_shipped,
                        SUM(
                            COALESCE(det.QUANTITY, 0)
                            * COALESCE(det.UNITPRICE, 0)
                            * (1 - COALESCE(CAST(NULLIF(TRIM(det.DISCPC), '') AS DOUBLE PRECISION), 0) / 100)
                        ) AS sales_amount,
                        MAX(COALESCE(so.CLOSED, 0)) AS header_closed,
                        MAX({line_closed_expr}) AS any_closed
                    {_SO_FROM}
                    WHERE {so_where_sql}
                    GROUP BY so.SOID
                ) y
            ) x
        """, so_params)
        so_row = cur.fetchone() or [0, 0, 0, 0, 0, 0, 0, 0, 0]

        period = request.args.get("period", "month")
        current_from = datetime.strptime(date_from, "%Y-%m-%d").date()
        current_to = datetime.strptime(date_to, "%Y-%m-%d").date()
        if period == "week":
            prev_from = current_from - timedelta(days=7)
            prev_to = current_to - timedelta(days=7)
        elif period == "month":
            first_this_month = current_from.replace(day=1)
            prev_to = first_this_month - timedelta(days=1)
            prev_from = prev_to.replace(day=1)
        else:
            period_days = max((current_to - current_from).days + 1, 1)
            prev_to = current_from - timedelta(days=1)
            prev_from = prev_to - timedelta(days=period_days - 1)

        prev_so_where_sql, prev_so_params = _so_where_clause(search, prev_from.isoformat(), prev_to.isoformat(), status, line_closed_expr)
        cur.execute(f"""
            SELECT
                SUM(
                    COALESCE(det.QUANTITY, 0)
                    * COALESCE(det.UNITPRICE, 0)
                    * (1 - COALESCE(CAST(NULLIF(TRIM(det.DISCPC), '') AS DOUBLE PRECISION), 0) / 100)
                )
            {_SO_FROM}
            WHERE {prev_so_where_sql}
        """, prev_so_params)
        prev_sales_amount = float((cur.fetchone() or [0])[0] or 0)

        do_where_sql, do_params = _do_where_clause("", date_from, date_to)
        cur.execute(f"""
            SELECT
                COUNT(DISTINCT ar.ARINVOICEID),
                COUNT(*)
            {_DO_FROM}
            WHERE {do_where_sql}
        """, do_params)
        do_row = cur.fetchone() or [0, 0]
        con.close()

        total_qty = float(so_row[6] or 0)
        shipped_qty = float(so_row[7] or 0)
        sales_amount = float(so_row[8] or 0)
        if prev_sales_amount:
            sales_change_pct = ((sales_amount - prev_sales_amount) / prev_sales_amount) * 100
        elif sales_amount > 0:
            sales_change_pct = 100
        else:
            sales_change_pct = 0
        item_total_qty = float(so_item_row[6] or 0)
        item_shipped_qty = float(so_item_row[7] or 0)
        menunggu = int(so_row[4] or 0)
        diproses = int(so_row[2] or 0)
        diterima = int(so_row[1] or 0)
        ditutup = int(so_row[3] or 0)
        pending_delivery = int(so_row[5] or 0)

        return jsonify({
            "period": request.args.get("period", "month"),
            "date_from": date_from,
            "date_to": date_to,
            "sales": {
                "current_amount": sales_amount,
                "previous_amount": prev_sales_amount,
                "change_pct": round(sales_change_pct, 2),
                "direction": "up" if sales_change_pct >= 0 else "down",
                "comparison_label": "minggu lalu" if period == "week" else ("bulan lalu" if period == "month" else "periode lalu"),
            },
            "so": {
                "total": int(so_row[0] or 0),
                "waiting": menunggu,
                "process": diproses,
                "received": diterima,
                "closed": ditutup,
                "pending_delivery": pending_delivery,
                "menunggu": menunggu,
                "diproses": diproses,
                "diterima": diterima,
                "ditutup": ditutup,
                "qty_order": total_qty,
                "qty_shipped": shipped_qty,
                "qty_belum_dikirim": max(total_qty - shipped_qty, 0),
                "sales_amount": sales_amount,
            },
            "so_items": {
                "total": int(so_item_row[0] or 0),
                "waiting": int(so_item_row[4] or 0),
                "process": int(so_item_row[2] or 0),
                "received": int(so_item_row[1] or 0),
                "closed": int(so_item_row[3] or 0),
                "pending_delivery": int(so_item_row[5] or 0),
                "menunggu": int(so_item_row[4] or 0),
                "diproses": int(so_item_row[2] or 0),
                "diterima": int(so_item_row[1] or 0),
                "ditutup": int(so_item_row[3] or 0),
                "qty_order": item_total_qty,
                "qty_shipped": item_shipped_qty,
                "qty_belum_dikirim": max(item_total_qty - item_shipped_qty, 0),
            },
            "do": {
                "total": int(do_row[0] or 0),
                "lines": int(do_row[1] or 0),
                "pending_delivery": pending_delivery,
                "belum_dikirim": pending_delivery,
            },
        })

    except Exception as e:
        print(f"Error api_penjualan_flow_summary: {e}")
        return jsonify({
            "period": request.args.get("period", "month"),
            "date_from": request.args.get("date_from", ""),
            "date_to": request.args.get("date_to", ""),
            "sales": {
                "current_amount": 0, "previous_amount": 0, "change_pct": 0,
                "direction": "up", "comparison_label": "periode lalu",
            },
            "so": {
                "total": 0, "waiting": 0, "process": 0, "received": 0, "closed": 0,
                "pending_delivery": 0, "menunggu": 0, "diproses": 0, "diterima": 0,
                "ditutup": 0, "qty_order": 0, "qty_shipped": 0, "qty_belum_dikirim": 0,
            },
            "so_items": {
                "total": 0, "waiting": 0, "process": 0, "received": 0, "closed": 0,
                "pending_delivery": 0, "menunggu": 0, "diproses": 0, "diterima": 0,
                "ditutup": 0, "qty_order": 0, "qty_shipped": 0, "qty_belum_dikirim": 0,
            },
            "do": {"total": 0, "lines": 0, "pending_delivery": 0, "belum_dikirim": 0},
            "error": str(e),
        }), 500


@app.route("/api/penjualan-so")
@jwt_required()
def api_penjualan_so():
    """Endpoint utama SO dengan pagination."""
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")   # open|process|received
        offset    = int(request.args.get("offset", 0))
        limit     = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        line_closed_expr = _so_line_closed_expr(cur)
        where_sql, params_where = _so_where_clause(search, date_from, date_to, status, line_closed_expr)
        so_select = _so_select_sql(line_closed_expr, _stock_code_product_expr(cur))

        # Data rows
        sql = f"""
            SELECT FIRST ? SKIP ?
                {so_select}
            {_SO_FROM}
            WHERE {where_sql}
            ORDER BY so.SODATE DESC, so.SONO, det.SEQ
        """
        cur.execute(sql, [limit, offset] + params_where)
        rows = cur.fetchall()

        # Total count (header SO, bukan baris)
        sql_count = f"""
            SELECT
                COUNT(*),
                COUNT(DISTINCT so.SOID)
            {_SO_FROM}
            WHERE {where_sql}
        """
        cur.execute(sql_count, params_where)
        count_row = cur.fetchone()
        total_rows = int(count_row[0] or 0)
        total_so = int(count_row[1] or 0)

        delivery_map = _get_so_delivery_map(cur, rows)
        spk_map = _get_so_spk_map(cur, rows)
        con.close()
        data = _build_so_rows(rows, delivery_map, spk_map)
        total_amount = sum(row.get("subtotal", 0) for row in data)

        return jsonify({
            "data": filter_record_columns("penjualan_so", data),
            "total_rows": total_rows,
            "total_so": total_so,
            "total_amount": total_amount,
        })

    except Exception as e:
        print(f"Error api_penjualan_so: {e}")
        return jsonify({"data": [], "total_rows": 0, "total_so": 0, "error": str(e)})


@app.route("/api/dashboard-sales-transactions")
@jwt_required()
def api_dashboard_sales_transactions():
    """Detail nomor transaksi untuk ranking penjualan di dashboard."""
    if not check_permission("dashboard"):
        return jsonify({"message": "Akses ditolak"}), 403
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403

    try:
        detail_type = request.args.get("type", "")
        code = request.args.get("code", "").strip()
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        offset = int(request.args.get("offset", 0))
        limit = min(int(request.args.get("limit", 100)), 100000)

        if detail_type == "month":
            month = request.args.get("month", "").strip()
            try:
                month_from = datetime.strptime(f"{month}-01", "%Y-%m-%d").date()
            except ValueError:
                return jsonify({"data": [], "total_rows": 0, "total_so": 0})
            if month_from.month == 12:
                next_month = month_from.replace(year=month_from.year + 1, month=1)
            else:
                next_month = month_from.replace(month=month_from.month + 1)
            month_to = next_month - timedelta(days=1)

            con = fdb.connect(**DB_CONFIG)
            cur = con.cursor()
            cur.execute("""
                SELECT FIRST ? SKIP ?
                    so.SONO,
                    so.SODATE,
                    so.PONO,
                    SUM(COALESCE(det.QUANTITY, 0) * COALESCE(det.UNITPRICE, 0)) AS GROSS_DPP,
                    SUM(
                        COALESCE(det.QUANTITY, 0)
                        * COALESCE(det.UNITPRICE, 0)
                        * (COALESCE(CAST(NULLIF(TRIM(det.DISCPC), '') AS DOUBLE PRECISION), 0) / 100)
                    ) AS DISCOUNT_AMOUNT,
                    SUM(
                        COALESCE(det.QUANTITY, 0)
                        * COALESCE(det.UNITPRICE, 0)
                        * (1 - COALESCE(CAST(NULLIF(TRIM(det.DISCPC), '') AS DOUBLE PRECISION), 0) / 100)
                    ) AS DPP_AMOUNT,
                    MAX(COALESCE(CAST(NULLIF(TRIM(det.DISCPC), '') AS DOUBLE PRECISION), 0)) AS MAX_DISC_PCT
                FROM SO so
                LEFT JOIN SODET det ON det.SOID = so.SOID
                WHERE det.ITEMNO IS NOT NULL
                  AND so.SODATE >= ?
                  AND so.SODATE <= ?
                GROUP BY so.SOID, so.SONO, so.SODATE, so.PONO
                ORDER BY so.SODATE DESC, so.SONO
            """, [limit, offset, month_from.isoformat(), month_to.isoformat()])
            rows = cur.fetchall()

            cur.execute("""
                SELECT COUNT(DISTINCT so.SOID)
                FROM SO so
                LEFT JOIN SODET det ON det.SOID = so.SOID
                WHERE det.ITEMNO IS NOT NULL
                  AND so.SODATE >= ?
                  AND so.SODATE <= ?
            """, [month_from.isoformat(), month_to.isoformat()])
            total_so = int((cur.fetchone() or [0])[0] or 0)
            con.close()

            data = []
            total_dpp = 0
            total_discount = 0
            for row in rows:
                discount_amount = float(row[4] or 0)
                dpp_amount = float(row[5] or 0)
                total_dpp += dpp_amount
                total_discount += discount_amount
                data.append({
                    "no_so": str(row[0] or "").strip(),
                    "tgl_so": str(row[1]) if row[1] else "",
                    "no_po": str(row[2] or "").strip(),
                    "gross_dpp": float(row[3] or 0),
                    "discount_amount": round(discount_amount, 2),
                    "discount_pct": float(row[6] or 0),
                    "dpp_amount": round(dpp_amount, 2),
                })

            return jsonify({
                "data": data,
                "total_rows": total_so,
                "total_so": total_so,
                "summary": {
                    "total_dpp": round(total_dpp, 2),
                    "total_discount": round(total_discount, 2),
                },
            })

        if detail_type not in ("product", "customer", "code_product") or (detail_type != "code_product" and not code):
            return jsonify({"data": [], "total_rows": 0, "total_so": 0})

        limit = min(limit, 300)

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        line_closed_expr = _so_line_closed_expr(cur)
        where_sql, params_where = _so_where_clause("", date_from, date_to, "", line_closed_expr)

        if detail_type == "product":
            where_sql += " AND det.ITEMNO = ?"
            params_where.append(code)
        elif detail_type == "code_product":
            code_product_expr = _stock_code_product_expr(cur)
            if code == "__EMPTY__":
                where_sql += f" AND COALESCE(TRIM({code_product_expr}), '') = ''"
            else:
                where_sql += f" AND UPPER(TRIM({code_product_expr})) = UPPER(?)"
                params_where.append(code)
        else:
            where_sql += " AND pd.PERSONNO = ?"
            params_where.append(code)

        so_select = _so_select_sql(line_closed_expr, _stock_code_product_expr(cur))
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                {so_select}
            {_SO_FROM}
            WHERE {where_sql}
            ORDER BY so.SODATE DESC, so.SONO, det.SEQ
        """, [limit, offset] + params_where)
        rows = cur.fetchall()

        cur.execute(f"""
            SELECT
                COUNT(*),
                COUNT(DISTINCT so.SOID)
            {_SO_FROM}
            WHERE {where_sql}
        """, params_where)
        count_row = cur.fetchone() or [0, 0]
        total_rows = int(count_row[0] or 0)
        total_so = int(count_row[1] or 0)

        delivery_map = _get_so_delivery_map(cur, rows)
        spk_map = _get_so_spk_map(cur, rows)
        con.close()

        data = _build_so_rows(rows, delivery_map, spk_map)
        return jsonify({
            "data": filter_record_columns("penjualan_so", data),
            "total_rows": total_rows,
            "total_so": total_so,
        })

    except Exception as e:
        print(f"Error api_dashboard_sales_transactions: {e}")
        return jsonify({"data": [], "total_rows": 0, "total_so": 0, "error": str(e)}), 500


@app.route("/api/penjualan-so/debug-status")
@jwt_required()
def api_penjualan_so_debug_status():
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        line_closed_expr = _so_line_closed_expr(cur)

        conditions = ["det.ITEMNO IS NOT NULL"]
        params = []
        if date_from:
            conditions.append("so.SODATE >= ?")
            params.append(date_from)
        if date_to:
            conditions.append("so.SODATE <= ?")
            params.append(date_to)
        where_sql = " AND ".join(conditions)

        cur.execute(f"""
            SELECT FIRST 30
                so.SONO,
                so.SODATE,
                det.ITEMNO,
                det.QUANTITY,
                det.QTYSHIPPED,
                {line_closed_expr} AS LINE_CLOSED
            {_SO_FROM}
            WHERE {where_sql}
            ORDER BY so.SODATE DESC, so.SONO
        """, params)

        rows = []
        for row in cur.fetchall():
            qty = float(row[3] or 0)
            qty_shipped = float(row[4] or 0)
            line_closed = int(row[5] or 0)
            if qty > 0 and qty_shipped >= qty:
                status_label = "Diterima"
            elif line_closed:
                status_label = "Ditutup"
            elif qty_shipped > 0:
                status_label = "Diproses"
            else:
                status_label = "Menunggu"
            rows.append({
                "no_so": str(row[0] or "").strip(),
                "tgl_so": str(row[1]) if row[1] else "",
                "itemno": str(row[2] or "").strip(),
                "qty": qty,
                "qty_shipped": qty_shipped,
                "line_closed": line_closed,
                "status_label": status_label,
            })
        con.close()

        return jsonify({"line_closed_expr": line_closed_expr, "rows": rows})

    except Exception as e:
        print(f"Error api_penjualan_so_debug_status: {e}")
        return jsonify({"line_closed_expr": None, "rows": [], "error": str(e)}), 500


@app.route("/api/penjualan-so/export")
@jwt_required()
def api_penjualan_so_export():
    """Export SEMUA data SO tanpa limit — untuk download Excel."""
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        line_closed_expr = _so_line_closed_expr(cur)
        where_sql, params_where = _so_where_clause(search, date_from, date_to, status, line_closed_expr)
        so_select = _so_select_sql(line_closed_expr, _stock_code_product_expr(cur))

        # Tidak pakai FIRST/SKIP — ambil semua
        sql = f"""
            SELECT {so_select}
            {_SO_FROM}
            WHERE {where_sql}
            ORDER BY so.SODATE DESC, so.SONO, det.SEQ
        """
        cur.execute(sql, params_where)
        rows = cur.fetchall()
        delivery_map = {}
        spk_map = {}
        for start in range(0, len(rows), 300):
            batch = rows[start:start + 300]
            delivery_map.update(_get_so_delivery_map(cur, batch))
            spk_map.update(_get_so_spk_map(cur, batch))
        con.close()

        data = _build_so_rows(rows, delivery_map, spk_map)
        return jsonify({"data": filter_record_columns("penjualan_so", data), "total_rows": len(data)})

    except Exception as e:
        print(f"Error api_penjualan_so_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/penjualan/export")
@jwt_required()
def api_penjualan_export():
    """Export SEMUA data Invoice Penjualan (ARINV) tanpa limit."""
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions = [
            "ar.DELIVERYORDER = '0'",
            "ar.INVOICETYPE = 1",
            "(ar.ISDP IS NULL OR ar.ISDP = 0)",
        ]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(ar.INVOICENO)          CONTAINING LOWER(?)
                OR LOWER(pd.NAME)            CONTAINING LOWER(?)
                OR LOWER(ar.PURCHASEORDERNO) CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO)         CONTAINING LOWER(?)
                OR LOWER(det.ITEMOVDESC)     CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search]

        if date_from:
            conditions.append("ar.INVOICEDATE >= ?")
            params_where.append(date_from)
        if date_to:
            conditions.append("ar.INVOICEDATE <= ?")
            params_where.append(date_to)

        where_sql = " AND ".join(conditions)

        sql = f"""
            SELECT
                ar.INVOICENO,
                ar.INVOICEDATE,
                pd.PERSONNO,
                pd.NAME,
                ar.PURCHASEORDERNO,
                ar.DESCRIPTION,
                det.ITEMNO,
                det.ITEMOVDESC,
                det.QUANTITY,
                det.ITEMUNIT,
                det.UNITPRICE,
                det.ITEMDISCPC,
                det.TAXCODES,
                ar.TAX1RATE,
                det.TAXABLEAMOUNT1,
                det.QUANTITY * det.UNITPRICE AS SUBTOTAL
            FROM ARINV ar
            LEFT JOIN PERSONDATA pd  ON pd.ID = ar.CUSTOMERID
            LEFT JOIN ARINVDET det   ON det.ARINVOICEID = ar.ARINVOICEID
            WHERE {where_sql}
            ORDER BY ar.INVOICEDATE DESC, ar.INVOICENO, det.SEQ
        """

        cur.execute(sql, params_where)
        rows = cur.fetchall()
        con.close()

        data = []
        for row in rows:
            qty      = float(row[8]  or 0)
            price    = float(row[10] or 0)
            disc_pc  = float(row[11] or 0)
            tax_rate = float(row[13] or 0)
            subtotal = qty * price * (1 - disc_pc / 100)
            ppn_amt  = subtotal * tax_rate / 100 if row[12] and str(row[12]).strip() else 0
            data.append({
                "no_penjualan":     str(row[0] or "").strip(),
                "tgl_penjualan":    str(row[1]) if row[1] else "",
                "no_pelanggan":     str(row[2] or "").strip(),
                "nama_pelanggan":   str(row[3] or "").strip(),
                "no_po":            str(row[4] or "").strip(),
                "deskripsi":        str(row[5] or "").strip(),
                "no_barang":        str(row[6] or "").strip(),
                "deskripsi_barang": str(row[7] or "").strip(),
                "qty":              qty,
                "uom":              str(row[9] or "").strip(),
                "price":            price,
                "disc_pct":         disc_pc,
                "ppn_kode":         str(row[12] or "").strip(),
                "ppn_rate":         tax_rate,
                "ppn_amount":       round(ppn_amt, 2),
                "amount":           round(subtotal + ppn_amt, 2),
            })

        return jsonify({"data": filter_record_columns("penjualan", data), "total_rows": len(data)})

    except Exception as e:
        print(f"Error api_penjualan_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


# ─── SPK (Surat Perintah Kerja / Work Order) ──────────────────────────────────
#
# Tabel:
#   WO       → header SPK  (ID, WONO, WODATE, EXPECTEDDATE, DESCRIPTION)
#   WODET    → detail item (WOID=WO.ID, ITEMNO, QUANTITY, UNIT, STATUS, NOJOB, JOBDESCRIPTION)
#   SO       → pesanan     (SOID=WODET.SOID → SO.SONO no pesanan, SO.PONO no PO customer)
#   ITEM     → info barang (ITEMDESCRIPTION, TIPEPERSEDIAAN)
#   ITEMHIST → tgl selesai (TXTYPE='FIN', INVOICEID=WODET.ID → MAX(TXDATE))
#
# Join key : WO.ID → WODET.WOID   (bukan WO.WOID)
# No Pesanan: WODET.SOID → SO.SOID → SO.SONO  (NULL = SPK internal)
# Tgl Selesai: MAX(ITEMHIST.TXDATE) WHERE TXTYPE='FIN' AND INVOICEID=WODET.ID
#
# STATUS WODET di database ini: 0=Diproses, 1=Ditutup, 2=Selesai
# TIPEPERSEDIAAN Easy: 0=Barang Jadi, 1=Non-Persediaan,
# 2=Barang Setengah Jadi, 3=Bahan Baku Pembantu, 4=Bahan Baku

# ─── FORMULA PRODUK (BOM) ────────────────────────────────────────────────────
def _formula_where_clause(search="", category="", status=""):
    conditions = ["1=1"]
    params = []

    if search:
        conditions.append("""(
            LOWER(b.BOMNO) CONTAINING LOWER(?)
            OR LOWER(b.DESCRIPTION) CONTAINING LOWER(?)
            OR LOWER(b.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
            OR LOWER(c.DESCRIPTION) CONTAINING LOWER(?)
        )""")
        params += [search] * 5

    if category:
        conditions.append("b.CATEGORYID = ?")
        params.append(category)

    if status == "active":
        conditions.append("COALESCE(b.SUSPENDED, 0) = 0")
    elif status == "inactive":
        conditions.append("COALESCE(b.SUSPENDED, 0) <> 0")

    return " AND ".join(conditions), params


def _build_formula_rows(rows):
    return [{
        "formula_id": int(row[0] or 0),
        "no_formula": str(row[1] or "").strip(),
        "kategori_produk": str(row[2] or "").strip(),
        "deskripsi_formula": str(row[3] or "").strip(),
        "no_barang": str(row[4] or "").strip(),
        "spesifikasi_produk": str(row[5] or "").strip(),
        "qty_build": float(row[6] or 0),
        "unit": str(row[7] or "").strip(),
        "status_code": int(row[8] or 0),
        "status": "Tidak Aktif" if int(row[8] or 0) else "Aktif",
        "total_material": int(row[9] or 0),
    } for row in rows]


_FORMULA_SELECT = """
    b.BOMID,
    b.BOMNO,
    c.DESCRIPTION AS CATEGORY,
    b.DESCRIPTION,
    b.ITEMNO,
    i.ITEMDESCRIPTION,
    b.QTYBUILD,
    b.UNIT,
    b.SUSPENDED,
    (SELECT COUNT(*) FROM BOMMATDET m WHERE m.BOMID = b.BOMID) AS TOTAL_MATERIAL
"""

_FORMULA_FROM = """
    FROM BOM b
    LEFT JOIN BOMCATEGORY c ON c.CATEGORYID = b.CATEGORYID
    LEFT JOIN ITEM i ON i.ITEMNO = b.ITEMNO
"""


@app.route("/api/formula")
@jwt_required()
def api_formula():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        category = request.args.get("category", "")
        status = request.args.get("status", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        where_sql, params_where = _formula_where_clause(search, category, status)

        cur.execute(f"""
            SELECT COUNT(*)
            {_FORMULA_FROM}
            WHERE {where_sql}
        """, params_where)
        total_rows = int(cur.fetchone()[0] or 0)

        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                {_FORMULA_SELECT}
            {_FORMULA_FROM}
            WHERE {where_sql}
            ORDER BY b.BOMNO
        """, [limit, offset] + params_where)
        data = _build_formula_rows(cur.fetchall())

        cur.execute("""
            SELECT CATEGORYID, DESCRIPTION
            FROM BOMCATEGORY
            ORDER BY DESCRIPTION
        """)
        categories = [
            {"value": str(row[0]), "label": str(row[1] or "").strip()}
            for row in cur.fetchall()
        ]

        con.close()
        return jsonify({
            "data": filter_record_columns("formula", data),
            "total": total_rows,
            "categories": categories,
        })
    except Exception as e:
        print(f"Error api_formula: {e}")
        return jsonify({"data": [], "total": 0, "categories": [], "error": str(e)})


@app.route("/api/formula/export")
@jwt_required()
def api_formula_export():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        category = request.args.get("category", "")
        status = request.args.get("status", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        where_sql, params_where = _formula_where_clause(search, category, status)
        cur.execute(f"""
            SELECT {_FORMULA_SELECT}
            {_FORMULA_FROM}
            WHERE {where_sql}
            ORDER BY b.BOMNO
        """, params_where)
        data = _build_formula_rows(cur.fetchall())
        con.close()
        return jsonify({"data": filter_record_columns("formula", data), "total": len(data)})
    except Exception as e:
        print(f"Error api_formula_export: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)})


@app.route("/api/formula/<int:formula_id>/materials")
@jwt_required()
def api_formula_materials(formula_id):
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        cur.execute("""
            SELECT
                m.SEQ,
                m.MATERIALNO,
                i.ITEMDESCRIPTION,
                m.MATERIALQTY,
                m.ITEMUNIT,
                m.COST,
                m.KETERANGAN
            FROM BOMMATDET m
            LEFT JOIN ITEM i ON i.ITEMNO = m.MATERIALNO
            WHERE m.BOMID = ?
            ORDER BY m.SEQ
        """, [formula_id])
        data = [{
            "seq": int(row[0] or 0) + 1,
            "no_barang": str(row[1] or "").strip(),
            "nama_barang": str(row[2] or "").strip(),
            "qty": float(row[3] or 0),
            "unit": str(row[4] or "").strip(),
            "cost": float(row[5] or 0),
            "keterangan": str(row[6] or "").strip(),
        } for row in cur.fetchall()]
        con.close()
        return jsonify({"data": data, "total": len(data)})
    except Exception as e:
        print(f"Error api_formula_materials: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)})


def _biaya_produksi_where_clause(search="", account="", status=""):
    conditions = ["1=1"]
    params = []

    if search:
        keyword = f"%{search.strip()}%"
        conditions.append("""
            (
                UPPER(CAST(d.DLABORNO AS VARCHAR(255))) LIKE UPPER(?)
                OR UPPER(CAST(d.DESCRIPTION AS VARCHAR(255))) LIKE UPPER(?)
                OR UPPER(CAST(d.GLACCOUNT AS VARCHAR(255))) LIKE UPPER(?)
                OR UPPER(CAST(g.ACCOUNTNAME AS VARCHAR(255))) LIKE UPPER(?)
            )
        """)
        params.extend([keyword, keyword, keyword, keyword])

    if account:
        conditions.append("d.GLACCOUNT = ?")
        params.append(account.strip())

    if status == "active":
        conditions.append("COALESCE(d.STATUS, 0) = 1")
    elif status == "inactive":
        conditions.append("COALESCE(d.STATUS, 0) <> 1")

    return " AND ".join(conditions), params


_BIAYA_PRODUKSI_SELECT = """
    d.DLABORNO,
    d.DESCRIPTION,
    d.COST,
    d.GLACCOUNT,
    g.ACCOUNTNAME,
    d.STATUS
"""

_BIAYA_PRODUKSI_FROM = """
    FROM DLABOR d
    LEFT JOIN GLACCNT g ON g.GLACCOUNT = d.GLACCOUNT
"""


def _build_biaya_produksi_rows(rows):
    return [{
        "no_biaya_produksi": str(row[0] or "").strip(),
        "deskripsi": str(row[1] or "").strip(),
        "biaya_per_jam": float(row[2] or 0),
        "no_akun": str(row[3] or "").strip(),
        "nama_akun": str(row[4] or "").strip(),
        "status_code": int(row[5] or 0),
        "status": "Aktif" if int(row[5] or 0) == 1 else "Tidak Aktif",
    } for row in rows]


@app.route("/api/biaya-produksi")
@jwt_required()
def api_biaya_produksi():
    if not check_permission("spk_biaya_produksi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        account = request.args.get("account", "")
        status = request.args.get("status", "")
        offset = max(int(request.args.get("offset", 0)), 0)
        limit = min(max(int(request.args.get("limit", 50)), 1), 500)

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        where_sql, params = _biaya_produksi_where_clause(search, account, status)

        cur.execute(f"""
            SELECT
                COUNT(*),
                SUM(CASE WHEN COALESCE(d.STATUS, 0) = 1 THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(d.STATUS, 0) <> 1 THEN 1 ELSE 0 END),
                SUM(COALESCE(d.COST, 0))
            {_BIAYA_PRODUKSI_FROM}
            WHERE {where_sql}
        """, params)
        summary_row = cur.fetchone()

        cur.execute(f"""
            SELECT FIRST ? SKIP ? {_BIAYA_PRODUKSI_SELECT}
            {_BIAYA_PRODUKSI_FROM}
            WHERE {where_sql}
            ORDER BY d.DLABORNO
        """, [limit, offset] + params)
        data = _build_biaya_produksi_rows(cur.fetchall())

        cur.execute("""
            SELECT DISTINCT d.GLACCOUNT, g.ACCOUNTNAME
            FROM DLABOR d
            LEFT JOIN GLACCNT g ON g.GLACCOUNT = d.GLACCOUNT
            WHERE d.GLACCOUNT IS NOT NULL
            ORDER BY d.GLACCOUNT
        """)
        accounts = [{
            "value": str(row[0] or "").strip(),
            "label": " - ".join(filter(None, (
                str(row[0] or "").strip(),
                str(row[1] or "").strip(),
            ))),
        } for row in cur.fetchall()]
        con.close()

        return jsonify({
            "data": filter_record_columns("biaya_produksi", data),
            "total": int(summary_row[0] or 0),
            "summary": {
                "total": int(summary_row[0] or 0),
                "aktif": int(summary_row[1] or 0),
                "tidak_aktif": int(summary_row[2] or 0),
                "total_biaya": float(summary_row[3] or 0),
            },
            "accounts": accounts,
        })
    except Exception as e:
        print(f"Error api_biaya_produksi: {e}")
        return jsonify({
            "data": [], "total": 0,
            "summary": {"total": 0, "aktif": 0, "tidak_aktif": 0, "total_biaya": 0},
            "accounts": [], "error": str(e),
        }), 500


@app.route("/api/biaya-produksi/export")
@jwt_required()
def api_biaya_produksi_export():
    if not check_permission("spk_biaya_produksi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        account = request.args.get("account", "")
        status = request.args.get("status", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        where_sql, params = _biaya_produksi_where_clause(search, account, status)
        cur.execute(f"""
            SELECT {_BIAYA_PRODUKSI_SELECT}
            {_BIAYA_PRODUKSI_FROM}
            WHERE {where_sql}
            ORDER BY d.DLABORNO
        """, params)
        data = _build_biaya_produksi_rows(cur.fetchall())
        con.close()
        return jsonify({
            "data": filter_record_columns("biaya_produksi", data),
            "total": len(data),
        })
    except Exception as e:
        print(f"Error api_biaya_produksi_export: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)}), 500


def _standarisasi_harga_where_clause(search="", status="", date_from="", date_to=""):
    conditions = ["1=1"]
    params = []

    if search:
        keyword = f"%{search.strip()}%"
        conditions.append("""
            (
                UPPER(CAST(s.NOSTANDARBRG AS VARCHAR(255))) LIKE UPPER(?)
                OR UPPER(CAST(s.DEKSRIPSI AS VARCHAR(255))) LIKE UPPER(?)
                OR UPPER(CAST(t.NAME AS VARCHAR(255))) LIKE UPPER(?)
            )
        """)
        params.extend([keyword, keyword, keyword])

    if status == "active":
        conditions.append("COALESCE(s.STATUS, 0) = 1")
    elif status == "inactive":
        conditions.append("COALESCE(s.STATUS, 0) <> 1")

    if date_from:
        conditions.append("s.TGLMULAIBRG >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("s.TGLMULAIBRG <= ?")
        params.append(date_to)

    return " AND ".join(conditions), params


_STANDARISASI_HARGA_SELECT = """
    s.IDSTANDARBRG,
    s.NOSTANDARBRG,
    s.DEKSRIPSI,
    s.TGLMULAIBRG,
    s.TGLSTANDARBRG,
    t.NAME,
    s.STATUS,
    (SELECT COUNT(*) FROM STANDARBIAYABRGDET d WHERE d.NOSTANDARBRG = s.NOSTANDARBRG)
"""

_STANDARISASI_HARGA_FROM = """
    FROM STANDARBIAYABRG s
    LEFT JOIN TEMPLATE t ON t.TEMPLATEID = s.TEMPLATEID
"""


def _date_to_iso(value):
    return value.isoformat() if value else None


def _build_standarisasi_harga_rows(rows):
    return [{
        "standar_id": int(row[0] or 0),
        "no_standarisasi": str(row[1] or "").strip(),
        "deskripsi": str(row[2] or "").strip(),
        "tanggal_mulai": _date_to_iso(row[3]),
        "tanggal_standarisasi": _date_to_iso(row[4]),
        "template": str(row[5] or "").strip(),
        "status_code": int(row[6] or 0),
        "status": "Aktif" if int(row[6] or 0) == 1 else "Tidak Aktif",
        "total_barang": int(row[7] or 0),
    } for row in rows]


FIFO_CATEGORIES = (
    "Bahan Baku Pembantu",
    "Bahan Baku",
    "Barang Setengah Jadi",
)

FIFO_FROM_SQL = """
    FROM ITEM i
    LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
    LEFT JOIN (
        SELECT ITEMNO, SUM(QUANTITY) AS STOCK_QTY
        FROM ITEMHIST
        GROUP BY ITEMNO
    ) s ON s.ITEMNO = i.ITEMNO
"""


def _fifo_item_unit_exprs(cur):
    columns = set(_get_table_columns(cur, "ITEM"))
    unit2_col = _match_column(columns, ("UNIT2", "ITEMUNIT2", "SECONDUNIT"))
    unit3_col = _match_column(columns, ("UNIT3", "ITEMUNIT3", "THIRDUNIT"))
    ratio2_col = _match_column(columns, ("RATIO2", "UNITRATIO2", "RATIOUNIT2"))
    ratio3_col = _match_column(columns, ("RATIO3", "UNITRATIO3", "RATIOUNIT3"))
    return {
        "unit2": f"i.{unit2_col}" if unit2_col else "CAST('' AS VARCHAR(50))",
        "unit3": f"i.{unit3_col}" if unit3_col else "CAST('' AS VARCHAR(50))",
        "ratio2": f"i.{ratio2_col}" if ratio2_col else "0",
        "ratio3": f"i.{ratio3_col}" if ratio3_col else "0",
    }


def _fifo_where_clause(search="", stock_qty_expr="COALESCE((SELECT SUM(h.QUANTITY) FROM ITEMHIST h WHERE h.ITEMNO = i.ITEMNO), 0)"):
    params = list(FIFO_CATEGORIES)
    conditions = [
        "COALESCE(i.ITEMTYPE, 0) = 0",
        "COALESCE(i.SUSPENDED, 0) = 0",
        f"COALESCE(c.NAME, '') IN ({_build_in_clause(FIFO_CATEGORIES)})",
        f"{stock_qty_expr} > 0",
    ]
    if search:
        conditions.append("""(
            LOWER(i.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
            OR LOWER(COALESCE(c.NAME, '')) CONTAINING LOWER(?)
        )""")
        params.extend([search, search, search])
    return " AND ".join(conditions), params


def _fifo_convert_stock(quantity, ratio):
    qty = float(quantity or 0)
    ratio_value = float(ratio or 0)
    if not ratio_value:
        return None
    return qty / ratio_value


def _fetch_fifo_cost_map(cur, item_nos):
    result = {}
    items = sorted({str(item or "").strip() for item in item_nos if str(item or "").strip()})
    if not items:
        return result

    has_fifo_detail = _table_has_columns(cur, "ITEMHIST_DETAIL2", ("ITEMHISTID", "FID", "QUANTITY"))
    if has_fifo_detail:
        try:
            incoming_rows = []
            for start in range(0, len(items), 100):
                chunk = items[start:start + 100]
                cur.execute(f"""
                    SELECT
                        h.ITEMNO,
                        h.ITEMHISTID,
                        h.TXDATE,
                        h.QUANTITY,
                        COALESCE(NULLIF(h.COST, 0), NULLIF(h.NEWCOST, 0), 0),
                        h.DESCRIPTION
                    FROM ITEMHIST h
                    WHERE h.ITEMNO IN ({_build_in_clause(chunk)})
                      AND COALESCE(h.QUANTITY, 0) > 0
                    ORDER BY h.ITEMNO, h.TXDATE, h.ITEMHISTID
                """, chunk)
                incoming_rows.extend(cur.fetchall())

            used_by_hist = {}
            hist_ids = [str(row[1] or "").strip() for row in incoming_rows if str(row[1] or "").strip()]
            for start in range(0, len(hist_ids), 900):
                chunk = hist_ids[start:start + 900]
                if not chunk:
                    continue
                cur.execute(f"""
                    SELECT FID, SUM(QUANTITY)
                    FROM ITEMHIST_DETAIL2
                    WHERE FID IN ({_build_in_clause(chunk)})
                    GROUP BY FID
                """, chunk)
                for fid, used_qty in cur.fetchall():
                    used_by_hist[str(fid or "").strip()] = float(used_qty or 0)

            for item_no, itemhist_id, txdate, quantity, unit_cost, description in incoming_rows:
                key = str(item_no or "").strip()
                hist_key = str(itemhist_id or "").strip()
                remaining_qty = float(quantity or 0) - float(used_by_hist.get(hist_key, 0) or 0)
                if remaining_qty <= 0:
                    continue
                cost = float(unit_cost or 0)
                if key not in result:
                    result[key] = {
                        "harga_fifo": cost,
                        "nilai_stock": 0.0,
                        "sumber_harga": "FIFO",
                        "fifo_layer_itemhist_id": hist_key,
                        "fifo_layer_date": str(txdate) if txdate else "",
                        "fifo_layer_qty": remaining_qty,
                        "fifo_layer_description": str(description or "").strip(),
                    }
                result[key]["nilai_stock"] = float(result[key].get("nilai_stock") or 0) + (remaining_qty * cost)
        except Exception as fifo_error:
            print(f"Error fifo stock valuation batch: {fifo_error}")

    for item_no in [item for item in items if item not in result]:
        cur.execute("""
            SELECT FIRST 1 TXDATE, ITEMHISTID,
                CASE
                    WHEN COALESCE(QUANTITY, 0) < 0 AND COALESCE(QUANTITY, 0) <> 0
                    THEN ABS(COALESCE(NULLIF(COST, 0), NULLIF(NEWCOST, 0), 0) / QUANTITY)
                    ELSE COALESCE(NULLIF(COST, 0), NULLIF(NEWCOST, 0), 0)
                END
            FROM ITEMHIST
            WHERE ITEMNO = ?
              AND COALESCE(NULLIF(COST, 0), NULLIF(NEWCOST, 0), 0) > 0
            ORDER BY TXDATE DESC, ITEMHISTID DESC
        """, [item_no])
        row = cur.fetchone()
        if row:
            _txdate, _itemhist_id, unit_cost = row
            result[item_no] = {
                "harga_fifo": float(unit_cost or 0),
                "nilai_stock": None,
                "sumber_harga": "Riwayat biaya terakhir",
            }
    return result


def _build_fifo_rows(rows, cost_by_item):
    data = []
    for row in rows:
        item_no = str(row[0] or "").strip()
        stock_qty = float(row[4] or 0)
        ratio2 = float(row[7] or 0)
        ratio3 = float(row[8] or 0)
        cost_info = cost_by_item.get(item_no, {})
        harga_fifo = float(cost_info.get("harga_fifo") or 0)
        nilai_stock = cost_info.get("nilai_stock")
        if nilai_stock is None:
            nilai_stock = stock_qty * harga_fifo
        data.append({
            "no_barang": item_no,
            "deskripsi_barang": str(row[1] or "").strip(),
            "kategori_barang": str(row[2] or "").strip(),
            "satuan_1": str(row[3] or "").strip(),
            "stok_satuan_1": round(stock_qty, 4),
            "satuan_2": str(row[5] or "").strip(),
            "stok_satuan_2": None if not str(row[5] or "").strip() else round(_fifo_convert_stock(stock_qty, ratio2) or 0, 4),
            "satuan_3": str(row[6] or "").strip(),
            "stok_satuan_3": None if not str(row[6] or "").strip() else round(_fifo_convert_stock(stock_qty, ratio3) or 0, 4),
            "harga_fifo": round(harga_fifo, 4),
            "nilai_stock": round(float(nilai_stock or 0), 2),
            "sumber_harga": str(cost_info.get("sumber_harga") or "").strip(),
        })
    return data


def _fifo_fetch_stock_by_item(cur, item_nos):
    result = {}
    items = sorted({str(item or "").strip() for item in item_nos if str(item or "").strip()})
    for start in range(0, len(items), 900):
        chunk = items[start:start + 900]
        cur.execute(f"""
            SELECT ITEMNO, SUM(QUANTITY)
            FROM ITEMHIST
            WHERE ITEMNO IN ({_build_in_clause(chunk)})
            GROUP BY ITEMNO
        """, chunk)
        for item_no, stock_qty in cur.fetchall():
            result[str(item_no or "").strip()] = float(stock_qty or 0)
    return result


def _get_fifo_summary_counts(cur):
    cur.execute(f"""
        SELECT COALESCE(c.NAME, ''), COUNT(*)
        FROM (
            SELECT ITEMNO, SUM(QUANTITY) AS STOCK_QTY
            FROM ITEMHIST
            GROUP BY ITEMNO
            HAVING SUM(QUANTITY) > 0
        ) s
        JOIN ITEM i ON i.ITEMNO = s.ITEMNO
        LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
        WHERE COALESCE(i.ITEMTYPE, 0) = 0
          AND COALESCE(i.SUSPENDED, 0) = 0
          AND COALESCE(c.NAME, '') IN ({_build_in_clause(FIFO_CATEGORIES)})
        GROUP BY c.NAME
        ORDER BY c.NAME
    """, list(FIFO_CATEGORIES))
    categories = [
        {"category": str(category or "").strip(), "count": int(count or 0)}
        for category, count in cur.fetchall()
    ]
    return categories, sum(item["count"] for item in categories)


def _get_fifo_search_data(cur, search="", offset=0, limit=50, include_total=False):
    unit_exprs = _fifo_item_unit_exprs(cur)
    params = list(FIFO_CATEGORIES)
    search_sql = ""
    if search:
        search_sql = """AND (
            LOWER(i.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
            OR LOWER(COALESCE(c.NAME, '')) CONTAINING LOWER(?)
        )"""
        params.extend([search, search, search])

    cur.execute(f"""
        SELECT FIRST 5000
            i.ITEMNO,
            i.ITEMDESCRIPTION,
            c.NAME,
            i.UNIT1,
            {unit_exprs["unit2"]},
            {unit_exprs["unit3"]},
            {unit_exprs["ratio2"]},
            {unit_exprs["ratio3"]}
        FROM ITEM i
        LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
        WHERE COALESCE(i.ITEMTYPE, 0) = 0
          AND COALESCE(i.SUSPENDED, 0) = 0
          AND COALESCE(c.NAME, '') IN ({_build_in_clause(FIFO_CATEGORIES)})
          {search_sql}
        ORDER BY c.NAME, i.ITEMNO
    """, params)
    candidate_rows = cur.fetchall()
    stock_by_item = _fifo_fetch_stock_by_item(cur, [row[0] for row in candidate_rows])
    rows = []
    category_counts = {}
    for row in candidate_rows:
        item_no = str(row[0] or "").strip()
        stock_qty = float(stock_by_item.get(item_no, 0) or 0)
        if stock_qty <= 0:
            continue
        category = str(row[2] or "").strip()
        category_counts[category] = category_counts.get(category, 0) + 1
        rows.append((
            row[0], row[1], row[2], row[3], stock_qty,
            row[4], row[5], row[6], row[7],
        ))

    total = len(rows)
    page_rows = rows[offset:offset + limit]
    data = _build_fifo_rows(page_rows, _fetch_fifo_cost_map(cur, [row[0] for row in page_rows]))
    if include_total:
        return {
            "data": data,
            "total": total,
            "summary": {
                "total_items": total,
                "total_stock_value": round(sum(float(row.get("nilai_stock") or 0) for row in data), 2),
                "categories": [
                    {"category": category, "count": count}
                    for category, count in sorted(category_counts.items())
                ],
            },
        }
    return data


def _get_fifo_page_data(cur, offset=0, limit=50, include_total=False):
    unit_exprs = _fifo_item_unit_exprs(cur)
    target_count = offset + limit
    collected = []
    candidate_skip = 0
    candidate_limit = max(min(limit * 3, 150), 50)
    scanned_all = False

    while len(collected) < target_count:
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                i.ITEMNO,
                i.ITEMDESCRIPTION,
                c.NAME,
                i.UNIT1,
                {unit_exprs["unit2"]},
                {unit_exprs["unit3"]},
                {unit_exprs["ratio2"]},
                {unit_exprs["ratio3"]}
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            WHERE COALESCE(i.ITEMTYPE, 0) = 0
              AND COALESCE(i.SUSPENDED, 0) = 0
              AND COALESCE(c.NAME, '') IN ({_build_in_clause(FIFO_CATEGORIES)})
            ORDER BY c.NAME, i.ITEMNO
        """, [candidate_limit, candidate_skip] + list(FIFO_CATEGORIES))
        candidate_rows = cur.fetchall()
        if not candidate_rows:
            scanned_all = True
            break

        stock_by_item = _fifo_fetch_stock_by_item(cur, [row[0] for row in candidate_rows])
        for row in candidate_rows:
            item_no = str(row[0] or "").strip()
            stock_qty = float(stock_by_item.get(item_no, 0) or 0)
            if stock_qty <= 0:
                continue
            collected.append((
                row[0], row[1], row[2], row[3], stock_qty,
                row[4], row[5], row[6], row[7],
            ))
            if len(collected) >= target_count:
                break
        candidate_skip += candidate_limit

    page_rows = collected[offset:offset + limit]
    data = _build_fifo_rows(page_rows, _fetch_fifo_cost_map(cur, [row[0] for row in page_rows]))
    has_next = not scanned_all or len(collected) > offset + len(page_rows)
    categories, total_items = _get_fifo_summary_counts(cur)
    total_estimate = total_items or (len(collected) if scanned_all else max(offset + len(page_rows) + (1 if has_next else 0), len(collected)))
    summary = {
        "total_items": total_estimate,
        "total_stock_value": round(sum(float(row.get("nilai_stock") or 0) for row in data), 2),
        "categories": categories,
    }
    if include_total:
        return {"data": data, "total": total_estimate, "summary": summary}
    return data


def get_fifo_data(search="", offset=0, limit=50, include_total=False):
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        if str(search or "").strip():
            result = _get_fifo_search_data(cur, search, offset, limit, include_total)
            con.close()
            return result

        result = _get_fifo_page_data(cur, offset, limit, include_total)
        con.close()
        return result

        unit_exprs = _fifo_item_unit_exprs(cur)
        where_sql, params = _fifo_where_clause(search)

        total = None
        summary = None
        if include_total:
            cur.execute(f"""
                SELECT COUNT(*)
                FROM ITEM i
                LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
                WHERE {where_sql}
            """, params)
            total = int(cur.fetchone()[0] or 0)

        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                i.ITEMNO,
                i.ITEMDESCRIPTION,
                c.NAME,
                i.UNIT1,
                COALESCE((SELECT SUM(h.QUANTITY) FROM ITEMHIST h WHERE h.ITEMNO = i.ITEMNO), 0),
                {unit_exprs["unit2"]},
                {unit_exprs["unit3"]},
                {unit_exprs["ratio2"]},
                {unit_exprs["ratio3"]}
            FROM ITEM i
            LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
            WHERE {where_sql}
            ORDER BY c.NAME, i.ITEMNO
        """, [limit, offset] + params)
        rows = cur.fetchall()
        item_nos = [str(row[0] or "").strip() for row in rows]
        data = _build_fifo_rows(rows, _fetch_fifo_cost_map(cur, item_nos))

        if include_total:
            cur.execute(f"""
                SELECT c.NAME, COUNT(*)
                FROM ITEM i
                LEFT JOIN ITEMCATEGORY c ON c.CATEGORYID = i.CATEGORYID
                WHERE {where_sql}
                GROUP BY c.NAME
                ORDER BY c.NAME
            """, params)
            categories = [
                {"category": str(category or "").strip(), "count": int(count or 0)}
                for category, count in cur.fetchall()
            ]
            summary = {
                "total_items": total or 0,
                "total_stock_value": round(sum(float(row.get("nilai_stock") or 0) for row in data), 2),
                "categories": categories,
            }
        con.close()
        if include_total:
            return {"data": data, "total": total or 0, "summary": summary}
        return data
    except Exception as e:
        print(f"Error get_fifo_data: {e}")
        empty = {"data": [], "total": 0, "summary": {"total_items": 0, "total_stock_value": 0, "categories": []}}
        return empty if include_total else []


@app.route("/api/fifo")
@jwt_required()
def api_fifo():
    if not check_permission("spk_fifo"):
        return jsonify({"message": "Akses ditolak"}), 403
    result = get_fifo_data(
        search=request.args.get("search", ""),
        offset=max(int(request.args.get("offset", 0)), 0),
        limit=min(max(int(request.args.get("limit", 50)), 1), 500),
        include_total=True,
    )
    return jsonify({
        "data": filter_record_columns("fifo", result.get("data", [])),
        "total": int(result.get("total") or 0),
        "summary": result.get("summary") or {},
    })


@app.route("/api/fifo/export")
@jwt_required()
def api_fifo_export():
    if not check_permission("spk_fifo"):
        return jsonify({"message": "Akses ditolak"}), 403
    data = get_fifo_data(
        search=request.args.get("search", ""),
        offset=0,
        limit=500000,
        include_total=False,
    )
    data = filter_record_columns("fifo", data)
    return jsonify({"data": data, "total_rows": len(data)})


@app.route("/api/standarisasi-harga")
@jwt_required()
def api_standarisasi_harga():
    if not check_permission("spk_standarisasi_harga"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        status = request.args.get("status", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        offset = max(int(request.args.get("offset", 0)), 0)
        limit = min(max(int(request.args.get("limit", 50)), 1), 500)
        where_sql, params = _standarisasi_harga_where_clause(
            search, status, date_from, date_to
        )

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        cur.execute(f"""
            SELECT
                COUNT(*),
                SUM(CASE WHEN COALESCE(s.STATUS, 0) = 1 THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(s.STATUS, 0) <> 1 THEN 1 ELSE 0 END),
                SUM((SELECT COUNT(*) FROM STANDARBIAYABRGDET d
                     WHERE d.NOSTANDARBRG = s.NOSTANDARBRG))
            {_STANDARISASI_HARGA_FROM}
            WHERE {where_sql}
        """, params)
        summary_row = cur.fetchone()

        cur.execute(f"""
            SELECT FIRST ? SKIP ? {_STANDARISASI_HARGA_SELECT}
            {_STANDARISASI_HARGA_FROM}
            WHERE {where_sql}
            ORDER BY s.TGLMULAIBRG DESC, s.IDSTANDARBRG DESC
        """, [limit, offset] + params)
        data = _build_standarisasi_harga_rows(cur.fetchall())
        con.close()

        return jsonify({
            "data": filter_record_columns("standarisasi_harga", data),
            "total": int(summary_row[0] or 0),
            "summary": {
                "total": int(summary_row[0] or 0),
                "aktif": int(summary_row[1] or 0),
                "tidak_aktif": int(summary_row[2] or 0),
                "total_barang": int(summary_row[3] or 0),
            },
        })
    except Exception as e:
        print(f"Error api_standarisasi_harga: {e}")
        return jsonify({
            "data": [], "total": 0,
            "summary": {"total": 0, "aktif": 0, "tidak_aktif": 0, "total_barang": 0},
            "error": str(e),
        }), 500


@app.route("/api/standarisasi-harga/export")
@jwt_required()
def api_standarisasi_harga_export():
    if not check_permission("spk_standarisasi_harga"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        status = request.args.get("status", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        where_sql, params = _standarisasi_harga_where_clause(
            search, status, date_from, date_to
        )

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        cur.execute(f"""
            SELECT {_STANDARISASI_HARGA_SELECT}
            {_STANDARISASI_HARGA_FROM}
            WHERE {where_sql}
            ORDER BY s.TGLMULAIBRG DESC, s.IDSTANDARBRG DESC
        """, params)
        data = _build_standarisasi_harga_rows(cur.fetchall())
        con.close()
        return jsonify({
            "data": filter_record_columns("standarisasi_harga", data),
            "total": len(data),
        })
    except Exception as e:
        print(f"Error api_standarisasi_harga_export: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)}), 500


@app.route("/api/standarisasi-harga/<int:standar_id>/details")
@jwt_required()
def api_standarisasi_harga_details(standar_id):
    if not check_permission("spk_standarisasi_harga"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        cur.execute("""
            SELECT NOSTANDARBRG, TGLMULAIBRG
            FROM STANDARBIAYABRG
            WHERE IDSTANDARBRG = ?
        """, [standar_id])
        standard_row = cur.fetchone()
        if not standard_row:
            con.close()
            return jsonify({"message": "Standarisasi harga tidak ditemukan"}), 404

        standard_no, effective_date = standard_row
        cur.execute("""
            SELECT
                d.IDSTANDARBIAYABRGDET,
                d.ITEMNO,
                i.ITEMDESCRIPTION,
                i.UNIT1,
                COALESCE((
                    SELECT FIRST 1
                        CASE
                            WHEN COALESCE(h.QUANTITY, 0) < 0
                                 AND COALESCE(h.QUANTITY, 0) <> 0
                            THEN ABS(COALESCE(h.COST, 0) / h.QUANTITY)
                            ELSE COALESCE(h.COST, 0)
                        END
                    FROM ITEMHIST h
                    WHERE h.ITEMNO = d.ITEMNO
                      AND COALESCE(h.COST, 0) <> 0
                    ORDER BY h.TXDATE DESC, h.ITEMHISTID DESC
                ), 0),
                (
                    SELECT FIRST 1 pd.NEWCOST
                    FROM STANDARBIAYABRGDET pd
                    JOIN STANDARBIAYABRG ps ON ps.NOSTANDARBRG = pd.NOSTANDARBRG
                    WHERE pd.ITEMNO = d.ITEMNO
                      AND (
                          ps.TGLMULAIBRG < ?
                          OR (ps.TGLMULAIBRG = ? AND ps.IDSTANDARBRG < ?)
                      )
                    ORDER BY ps.TGLMULAIBRG DESC, ps.IDSTANDARBRG DESC
                ),
                (
                    SELECT FIRST 1 ps.NOSTANDARBRG
                    FROM STANDARBIAYABRGDET pd
                    JOIN STANDARBIAYABRG ps ON ps.NOSTANDARBRG = pd.NOSTANDARBRG
                    WHERE pd.ITEMNO = d.ITEMNO
                      AND (
                          ps.TGLMULAIBRG < ?
                          OR (ps.TGLMULAIBRG = ? AND ps.IDSTANDARBRG < ?)
                      )
                    ORDER BY ps.TGLMULAIBRG DESC, ps.IDSTANDARBRG DESC
                ),
                d.NEWCOST
            FROM STANDARBIAYABRGDET d
            LEFT JOIN ITEM i ON i.ITEMNO = d.ITEMNO
            WHERE d.NOSTANDARBRG = ?
            ORDER BY d.ITEMNO
        """, [
            effective_date, effective_date, standar_id,
            effective_date, effective_date, standar_id,
            standard_no,
        ])
        data = [{
            "detail_id": int(row[0] or 0),
            "no_barang": str(row[1] or "").strip(),
            "deskripsi_barang": str(row[2] or "").strip(),
            "unit": str(row[3] or "").strip(),
            "biaya_barang": float(row[4] or 0),
            "biaya_standar_terakhir": float(row[5] or 0),
            "no_standar_terakhir": str(row[6] or "").strip(),
            "biaya_standar_baru": float(row[7] or 0),
        } for row in cur.fetchall()]
        con.close()
        return jsonify({"data": data, "total": len(data)})
    except Exception as e:
        print(f"Error api_standarisasi_harga_details: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)}), 500


def _monitoring_formula_product_expr(cur):
    column = _siinas_pick_column(
        _get_table_columns(cur, "ITEM"), ("ITEMRESERVED6", "RESERVED6", "PRODUCT")
    )
    return f"TRIM(i.{column})" if column else "CAST('' AS VARCHAR(255))"


def _monitoring_formula_where_clause(search="", date_from="", date_to="", wodet_id="", no_spk="", product="", product_expr="CAST('' AS VARCHAR(255))", wodet_ids=None):
    conditions = ["1=1"]
    params = []

    if search:
        conditions.append("""(
            LOWER(w.WONO) CONTAINING LOWER(?)
            OR LOWER(det.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(det.JOBDESCRIPTION) CONTAINING LOWER(?)
            OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
            OR LOWER(so.SONO) CONTAINING LOWER(?)
            OR LOWER(so.PONO) CONTAINING LOWER(?)
            OR EXISTS (
                SELECT 1
                FROM WODETEXPENSE e
                WHERE e.WODETID = det.ID
                  AND LOWER(e.DLBORNO) CONTAINING LOWER(?)
            )
        )""")
        params += [search] * 7

    if date_from:
        conditions.append("w.WODATE >= ?")
        params.append(date_from)

    if date_to:
        conditions.append("w.WODATE <= ?")
        params.append(date_to)

    if wodet_id:
        conditions.append("det.ID = ?")
        params.append(int(wodet_id))

    if wodet_ids:
        conditions.append(f"det.ID IN ({','.join('?' for _ in wodet_ids)})")
        params.extend(wodet_ids)

    if no_spk:
        conditions.append("w.WONO = ?")
        params.append(no_spk)

    if product:
        conditions.append(f"{product_expr} = ?")
        params.append(product)

    return " AND ".join(conditions), params


def _qty_match(left, right):
    return abs(float(left or 0) - float(right or 0)) <= 0.0001


def _compare_material_map(source, target, missing_label="Berkurang", extra_label="Bertambah"):
    material_nos = set(source) | set(target)
    if not material_nos:
        return "Tidak Ada Material"

    has_missing = any(no in source and no not in target for no in material_nos)
    has_extra = any(no not in source and no in target for no in material_nos)
    has_qty_diff = any(
        no in source and no in target and not _qty_match(source[no].get("qty"), target[no].get("qty"))
        for no in material_nos
    )

    if not has_missing and not has_extra and not has_qty_diff:
        return "Sesuai"
    if has_missing and not has_extra and not has_qty_diff:
        return missing_label
    if has_extra and not has_missing and not has_qty_diff:
        return extra_label
    return "Berbeda"


def _material_status(formula_qty, spk_qty, spm_qty):
    has_formula = formula_qty is not None
    has_spk = spk_qty is not None
    has_spm = spm_qty is not None

    if has_formula and has_spk:
        if _qty_match(formula_qty, spk_qty):
            formula_spk = "Sesuai"
        elif float(spk_qty or 0) > float(formula_qty or 0):
            formula_spk = "SPK Bertambah"
        else:
            formula_spk = "SPK Berkurang"
    elif has_formula and not has_spk:
        formula_spk = "Tidak Ada di SPK"
    elif not has_formula and has_spk:
        formula_spk = "Tambahan di SPK"
    else:
        formula_spk = "-"

    if has_spk and has_spm:
        if _qty_match(spk_qty, spm_qty):
            spk_spm = "Sesuai"
        elif float(spm_qty or 0) > float(spk_qty or 0):
            spk_spm = "SPM Bertambah"
        else:
            spk_spm = "SPM Berkurang"
    elif has_spk and not has_spm:
        spk_spm = "Belum Ditarik"
    elif not has_spk and has_spm:
        spk_spm = "Tambahan di SPM"
    else:
        spk_spm = "-"

    return formula_spk, spk_spm


def _source_label(*sources):
    active = [label for label, present in sources if present]
    if not active:
        return "-"
    if len(active) == 1:
        return f"{active[0]} Saja"
    return " & ".join(active)


def _comparison_status(formula_qty, spk_qty, spm_qty=None):
    has_formula = formula_qty is not None
    has_spk = spk_qty is not None
    has_spm = spm_qty is not None
    if has_formula and has_spk:
        return "Sesuai" if _qty_match(formula_qty, spk_qty) else "Qty Berbeda"
    if has_formula:
        return "Tidak Dipakai di SPK"
    if has_spk:
        return "Tambahan di SPK"
    if has_spm:
        return "Tambahan di SPM"
    return "-"


def _formula_spk_status_from_materials(materials):
    statuses = [
        item.get("formula_spk_status")
        for item in materials
        if item.get("formula_spk_status") and item.get("formula_spk_status") != "-"
    ]
    if not statuses:
        return "Tidak Ada Material"
    if all(status == "Sesuai" for status in statuses):
        return "Sesuai"

    non_match_statuses = {status for status in statuses if status != "Sesuai"}
    if len(non_match_statuses) == 1:
        return next(iter(non_match_statuses))
    return "Berbeda"


def _cost_status(formula_cost, spk_cost):
    if formula_cost is None and spk_cost is None:
        return "-"
    if formula_cost is not None and spk_cost is None:
        return "Tidak Ada di SPK"
    if formula_cost is None and spk_cost is not None:
        return "Tambahan di SPK"
    if _qty_match(float(formula_cost or 0), float(spk_cost or 0)):
        return "Sesuai"
    if float(spk_cost or 0) > float(formula_cost or 0):
        return "SPK Bertambah"
    return "SPK Berkurang"


def _fetch_material_maps(cur, wodet_id, item_no, qty_spk):
    cur.execute("""
        SELECT FIRST 1 BOMID, BOMNO, QTYBUILD
        FROM BOM
        WHERE ITEMNO = ?
        ORDER BY SUSPENDED, BOMNO
    """, [item_no])
    formula_row = cur.fetchone()
    formula_id = int(formula_row[0] or 0) if formula_row else 0
    no_formula = str(formula_row[1] or "").strip() if formula_row else ""
    qty_build = float(formula_row[2] or 1) if formula_row else 1
    multiplier = float(qty_spk or 0) / qty_build if qty_build else float(qty_spk or 0)

    formula_map = {}
    if formula_id:
        cur.execute("""
            SELECT m.MATERIALNO, m.MATERIALQTY, m.ITEMUNIT, i.ITEMDESCRIPTION
            FROM BOMMATDET m
            LEFT JOIN ITEM i ON i.ITEMNO = m.MATERIALNO
            WHERE m.BOMID = ?
            ORDER BY m.MATERIALNO
        """, [formula_id])
        for material_no, qty, unit, name in cur.fetchall():
            key = str(material_no or "").strip()
            if not key:
                continue
            formula_map[key] = {
                "qty": float(qty or 0) * multiplier,
                "unit": str(unit or "").strip(),
                "name": str(name or "").strip(),
            }

    cur.execute("""
        SELECT w.ITEMNO, SUM(w.QUANTITY), MAX(w.UNIT), MAX(i.ITEMDESCRIPTION)
        FROM WODETMAT w
        LEFT JOIN ITEM i ON i.ITEMNO = w.ITEMNO
        WHERE w.WODETID = ?
        GROUP BY w.ITEMNO
        ORDER BY w.ITEMNO
    """, [wodet_id])
    spk_map = {
        str(row[0] or "").strip(): {
            "qty": float(row[1] or 0),
            "unit": str(row[2] or "").strip(),
            "name": str(row[3] or "").strip(),
        }
        for row in cur.fetchall()
        if str(row[0] or "").strip()
    }

    cur.execute("""
        SELECT md.ITEMNO, SUM(md.QUANTITY), MAX(md.UNIT), MAX(i.ITEMDESCRIPTION)
        FROM MATRLSDET md
        LEFT JOIN ITEM i ON i.ITEMNO = md.ITEMNO
        WHERE md.WODETID = ?
           OR md.WODETID IN (SELECT w.ID FROM WODETMAT w WHERE w.WODETID = ?)
        GROUP BY md.ITEMNO
        ORDER BY md.ITEMNO
    """, [wodet_id, wodet_id])
    spm_map = {
        str(row[0] or "").strip(): {
            "qty": float(row[1] or 0),
            "unit": str(row[2] or "").strip(),
            "name": str(row[3] or "").strip(),
        }
        for row in cur.fetchall()
        if str(row[0] or "").strip()
    }

    return no_formula, formula_map, spk_map, spm_map


def _build_in_clause(values, cast_type=None):
    placeholder = "?"
    if cast_type:
        placeholder = f"CAST(? AS {cast_type})"
    return ",".join([placeholder] * len(values))


def _record_spk_material_qty_snapshots(material_maps, include_history=True):
    """Record a baseline/change only after Easy returns a valid SPK material row."""
    observed_at = datetime.now().isoformat(timespec="seconds")
    snapshot_data = {}
    dashboard_con = connect_dashboard_db()
    try:
        dashboard_cur = dashboard_con.cursor()
        for wodet_id, maps in material_maps.items():
            for material_no, material in maps.get("spk_map", {}).items():
                qty = float(material.get("qty") or 0)
                unit = str(material.get("unit") or "").strip()
                dashboard_cur.execute("""
                    INSERT OR IGNORE INTO spk_material_qty_snapshots
                    (wodet_id, material_no, current_qty, previous_qty, unit,
                     first_seen_at, last_seen_at, changed_at)
                    VALUES (?, ?, ?, NULL, ?, ?, ?, NULL)
                """, [wodet_id, material_no, qty, unit, observed_at, observed_at])
                inserted = dashboard_cur.rowcount > 0
                if inserted:
                    dashboard_cur.execute("""
                        INSERT INTO spk_material_qty_history
                        (wodet_id, material_no, old_qty, new_qty, unit, detected_at)
                        VALUES (?, ?, NULL, ?, ?, ?)
                    """, [wodet_id, material_no, qty, unit, observed_at])
                else:
                    dashboard_cur.execute("""
                        SELECT current_qty
                        FROM spk_material_qty_snapshots
                        WHERE wodet_id = ? AND material_no = ?
                    """, [wodet_id, material_no])
                    current_row = dashboard_cur.fetchone()
                    old_qty = float(current_row[0] or 0) if current_row else qty
                    if not _qty_match(old_qty, qty):
                        dashboard_cur.execute("""
                            UPDATE spk_material_qty_snapshots
                            SET previous_qty = current_qty,
                                current_qty = ?, unit = ?, last_seen_at = ?, changed_at = ?
                            WHERE wodet_id = ? AND material_no = ?
                              AND ABS(current_qty - ?) <= 0.0001
                        """, [qty, unit, observed_at, observed_at, wodet_id, material_no, old_qty])
                        if dashboard_cur.rowcount > 0:
                            dashboard_cur.execute("""
                                INSERT INTO spk_material_qty_history
                                (wodet_id, material_no, old_qty, new_qty, unit, detected_at)
                                VALUES (?, ?, ?, ?, ?, ?)
                            """, [wodet_id, material_no, old_qty, qty, unit, observed_at])
                    else:
                        dashboard_cur.execute("""
                            UPDATE spk_material_qty_snapshots
                            SET unit = ?, last_seen_at = ?
                            WHERE wodet_id = ? AND material_no = ?
                        """, [unit, observed_at, wodet_id, material_no])

                if not include_history:
                    continue

                dashboard_cur.execute("""
                    SELECT current_qty, previous_qty, changed_at
                    FROM spk_material_qty_snapshots
                    WHERE wodet_id = ? AND material_no = ?
                """, [wodet_id, material_no])
                state = dashboard_cur.fetchone()
                dashboard_cur.execute("""
                    SELECT old_qty, new_qty, unit, detected_at
                    FROM spk_material_qty_history
                    WHERE wodet_id = ? AND material_no = ?
                    ORDER BY detected_at DESC, id DESC
                    LIMIT 50
                """, [wodet_id, material_no])
                history = [
                    {
                        "old_qty": row[0],
                        "new_qty": row[1],
                        "unit": row[2] or "",
                        "detected_at": row[3],
                    }
                    for row in dashboard_cur.fetchall()
                ]
                snapshot_data[(int(wodet_id), material_no)] = {
                    "current_qty": state[0] if state else qty,
                    "previous_qty": state[1] if state else None,
                    "changed_at": state[2] if state else None,
                    "history": history,
                }
        dashboard_con.commit()
        return snapshot_data
    except Exception:
        dashboard_con.rollback()
        raise
    finally:
        dashboard_con.close()


def _fetch_material_maps_batch(cur, work_rows):
    result = {
        row["wodet_id"]: {
            "no_formula": "",
            "formula_map": {},
            "spk_map": {},
            "spm_map": {},
            "spm_documents_by_material": {},
            "stock_map": {},
            "formula_production_map": {},
            "spk_production_map": {},
            "qty_build": 1.0,
            "formula_material_cost": 0.0,
            "formula_production_cost": 0.0,
            "spk_material_cost": 0.0,
            "spk_production_cost": 0.0,
        }
        for row in work_rows
    }
    if not work_rows:
        return result

    item_nos = sorted({row["item_no"] for row in work_rows if row["item_no"]})
    wodet_ids = [row["wodet_id"] for row in work_rows if row["wodet_id"]]
    qty_by_wodet = {row["wodet_id"]: row["qty_spk"] for row in work_rows if row["wodet_id"]}
    work_date_by_wodet = {row["wodet_id"]: row.get("tanggal") for row in work_rows if row["wodet_id"]}
    wodet_by_item = {}
    for row in work_rows:
        wodet_by_item.setdefault(row["item_no"], []).append(row["wodet_id"])

    bom_by_item = {}
    if item_nos:
        cur.execute(f"""
            SELECT ITEMNO, BOMID, BOMNO, QTYBUILD, MATCOST, DLABORCOST, MOHCOST, EXPENSECOST, UPDATEDATE
            FROM BOM
            WHERE ITEMNO IN ({_build_in_clause(item_nos, "VARCHAR(255)")})
            ORDER BY ITEMNO, SUSPENDED, BOMNO
        """, item_nos)
        for item_no, bom_id, bom_no, qty_build, mat_cost, dlabor_cost, moh_cost, expense_cost, update_date in cur.fetchall():
            item_key = str(item_no or "").strip()
            if item_key in bom_by_item:
                continue
            bom_by_item[item_key] = {
                "bom_id": int(bom_id or 0),
                "bom_no": str(bom_no or "").strip(),
                "updatedate": update_date,
                "qty_build": float(qty_build or 1) or 1,
                "material_cost": float(mat_cost or 0),
                "production_cost": float(dlabor_cost or 0) + float(moh_cost or 0) + float(expense_cost or 0),
            }

    bom_ids = sorted({bom["bom_id"] for bom in bom_by_item.values() if bom["bom_id"]})
    formula_materials_by_bom = {}
    if bom_ids:
        cur.execute(f"""
            SELECT
                m.BOMID,
                m.MATERIALNO,
                SUM(m.MATERIALQTY),
                MAX(m.ITEMUNIT),
                MAX(i.ITEMDESCRIPTION),
                SUM(
                    COALESCE(m.MATERIALQTY, 0) *
                    COALESCE(NULLIF(m.COSTUNIT, 0), NULLIF(m.COST, 0), 0)
                )
            FROM BOMMATDET m
            LEFT JOIN ITEM i ON i.ITEMNO = m.MATERIALNO
            WHERE m.BOMID IN ({_build_in_clause(bom_ids)})
            GROUP BY m.BOMID, m.MATERIALNO
            ORDER BY m.MATERIALNO
        """, bom_ids)
        for bom_id, material_no, qty, unit, name, cost in cur.fetchall():
            key = str(material_no or "").strip()
            if not key:
                continue
            formula_materials_by_bom.setdefault(int(bom_id or 0), {})[key] = {
                "qty": float(qty or 0),
                "unit": str(unit or "").strip(),
                "name": str(name or "").strip(),
                "cost": float(cost or 0),
            }

    formula_production_by_bom = {}
    if bom_ids:
        cur.execute(f"""
            SELECT
                x.BOMID,
                x.COSTNO,
                MAX(x.DESCRIPTION),
                SUM(x.QTY),
                MAX(x.UNIT_COST),
                SUM(x.QTY * x.UNIT_COST),
                MAX(x.CATEGORY)
            FROM (
                SELECT
                    d.BOMID,
                    d.DLABORNO AS COSTNO,
                    COALESCE(l.DESCRIPTION, d.DLABORNO) AS DESCRIPTION,
                    COALESCE(d.DLABORQTY, 0) AS QTY,
                    COALESCE(NULLIF(d.COST, 0), NULLIF(l.COST, 0), 0) AS UNIT_COST,
                    'Tenaga Kerja' AS CATEGORY
                FROM BOMDLABORDET d
                LEFT JOIN DLABOR l ON l.DLABORNO = d.DLABORNO
                WHERE d.BOMID IN ({_build_in_clause(bom_ids)})

                UNION ALL

                SELECT
                    m.BOMID,
                    m.MOHNO AS COSTNO,
                    COALESCE(h.DESCRIPTION, m.MOHNO) AS DESCRIPTION,
                    COALESCE(m.MOHQTY, 0) AS QTY,
                    COALESCE(NULLIF(m.COST, 0), NULLIF(h.COST, 0), 0) AS UNIT_COST,
                    'Overhead' AS CATEGORY
                FROM BOMMOHDET m
                LEFT JOIN MOH h ON h.MOHNO = m.MOHNO
                WHERE m.BOMID IN ({_build_in_clause(bom_ids)})
            ) x
            GROUP BY x.BOMID, x.COSTNO
            ORDER BY x.BOMID, x.COSTNO
        """, bom_ids + bom_ids)
        for bom_id, cost_no, description, qty, unit_cost, total_cost, category in cur.fetchall():
            key = str(cost_no or "").strip()
            if not key:
                continue
            formula_production_by_bom.setdefault(int(bom_id or 0), {})[key] = {
                "cost_no": key,
                "description": str(description or "").strip(),
                "qty": float(qty or 0),
                "unit_cost": float(unit_cost or 0),
                "cost": float(total_cost or 0),
                "category": str(category or "").strip(),
            }

    material_standard_cost_by_item = {}
    material_cost_by_item = {}
    material_nos = sorted({
        material_no
        for materials in formula_materials_by_bom.values()
        for material_no in materials
    })
    if material_nos:
        cur.execute(f"""
            SELECT d.ITEMNO, s.TGLMULAIBRG, s.TGLSTANDARBRG, s.NOSTANDARBRG, d.NEWCOST
            FROM STANDARBIAYABRG s
            JOIN STANDARBIAYABRGDET d ON d.NOSTANDARBRG = s.NOSTANDARBRG
            WHERE d.ITEMNO IN ({_build_in_clause(material_nos, "VARCHAR(255)")})
            ORDER BY d.ITEMNO, s.TGLMULAIBRG DESC
        """, material_nos)
        for material_no, effective_date, standard_date, standard_no, cost in cur.fetchall():
            key = str(material_no or "").strip()
            if key:
                material_standard_cost_by_item.setdefault(key, []).append({
                    # Match Easy's GETLASTITEMCOST(TGL): it uses TGLMULAIBRG
                    # and takes the first matching row, even if NEWCOST is 0.
                    "effective_date": effective_date,
                    "cost": float(cost) if cost is not None else None,
                    "standard_no": str(standard_no or "").strip(),
                })

        cur.execute(f"""
            SELECT ITEMNO, TXDATE, TXTYPE, COST
            FROM ITEMHIST
            WHERE ITEMNO IN ({_build_in_clause(material_nos, "VARCHAR(255)")})
              AND TXTYPE IN ('P', 'C', 'CD', 'AV', 'DIT', 'DOH', 'DPR', 'FIN')
            ORDER BY ITEMNO, TXDATE DESC, ITEMHISTID DESC
        """, material_nos)
        for material_no, tx_date, tx_type, cost in cur.fetchall():
            key = str(material_no or "").strip()
            if not key:
                continue
            material_cost_by_item.setdefault(key, []).append({
                "tx_date": tx_date,
                "cost": float(cost) if cost is not None else None,
            })

    for item_no, bom in bom_by_item.items():
        for wodet_id in wodet_by_item.get(item_no, []):
            multiplier = float(qty_by_wodet.get(wodet_id) or 0) / bom["qty_build"]
            result[wodet_id]["no_formula"] = bom["bom_no"]
            result[wodet_id]["qty_build"] = bom["qty_build"]
            result[wodet_id]["formula_material_cost"] = bom["material_cost"]
            result[wodet_id]["formula_production_cost"] = bom["production_cost"]
            bom_materials = formula_materials_by_bom.get(bom["bom_id"], {})
            for material_no, material in formula_materials_by_bom.get(bom["bom_id"], {}).items():
                raw_cost = float(material.get("cost") or 0)
                allocated_cost = raw_cost
                bom_date = bom.get("updatedate")
                standard_cost = None
                for standard_row in material_standard_cost_by_item.get(material_no, []):
                    effective_date = standard_row.get("effective_date")
                    if effective_date and (not bom_date or effective_date <= bom_date):
                        standard_cost = standard_row.get("cost")
                        break
                fifo_cost = None
                for fifo_row in material_cost_by_item.get(material_no, []):
                    tx_date = fifo_row.get("tx_date")
                    if not bom_date or not tx_date or tx_date <= bom_date:
                        fifo_cost = fifo_row.get("cost")
                        break
                if not allocated_cost and standard_cost is not None:
                    allocated_cost = standard_cost * float(material.get("qty") or 0)
                elif not allocated_cost and fifo_cost is not None:
                    allocated_cost = fifo_cost * float(material.get("qty") or 0)
                result[wodet_id]["formula_map"][material_no] = {
                    **material,
                    "qty": material["qty"],
                    "cost": allocated_cost,
                    "cost_estimated": not raw_cost and standard_cost is None and fifo_cost is None and bool(allocated_cost),
                }
            for cost_no, production in formula_production_by_bom.get(bom["bom_id"], {}).items():
                result[wodet_id]["formula_production_map"][cost_no] = {
                    **production,
                    "qty": production["qty"],
                    "cost": production["cost"],
                }

    if wodet_ids:
        wodetmat_columns = set(_get_table_columns(cur, "WODETMAT"))
        cost_description_column = _match_column(wodetmat_columns, (
            "COSTDESCRIPTION", "COSTDESC", "COST_DESCR", "COST_DESCRIP",
            "COSTMETHOD", "COSTSOURCE", "HPPMETHOD", "HPPDESC",
            "DESKRIPSIBIAYA", "BIAYADESC",
        ))
        cost_description_expr = (
            f"MAX(CAST(w.{cost_description_column} AS VARCHAR(255)))"
            if cost_description_column else "NULL"
        )
        cur.execute(f"""
            SELECT
                w.WODETID,
                w.ITEMNO,
                SUM(w.QUANTITY),
                MAX(w.UNIT),
                MAX(i.ITEMDESCRIPTION),
                MAX(i.MINIMUMQTY),
                MAX(
                    CASE
                        WHEN COALESCE(w.COSTUNIT, 0) > 0
                        THEN COALESCE(w.COSTUNIT, 0)
                        WHEN COALESCE(w.QUANTITY, 0) <> 0
                        THEN COALESCE(w.COST, 0) / w.QUANTITY
                        ELSE 0
                    END
                ),
                {cost_description_expr},
                SUM(
                    CASE
                        WHEN COALESCE(w.COST, 0) <> 0
                        THEN CAST(COALESCE(w.COST, 0) AS DOUBLE PRECISION)
                        ELSE CAST(COALESCE(w.QUANTITY, 0) AS DOUBLE PRECISION)
                             * CAST(COALESCE(w.COSTUNIT, 0) AS DOUBLE PRECISION)
                    END
                )
            FROM WODETMAT w
            LEFT JOIN ITEM i ON i.ITEMNO = w.ITEMNO
            WHERE w.WODETID IN ({_build_in_clause(wodet_ids)})
            GROUP BY w.WODETID, w.ITEMNO
            ORDER BY w.WODETID, w.ITEMNO
        """, wodet_ids)
        spk_material_sources = []
        for wodet_id, item_no, qty, unit, name, minimum_qty, unit_cost, cost_description, cost in cur.fetchall():
            key = str(item_no or "").strip()
            target_id = int(wodet_id or 0)
            if target_id not in result or not key:
                continue
            result[target_id]["spk_material_cost"] += float(cost or 0)
            spk_material_sources.append({
                "wodet_id": target_id,
                "item_no": key,
                "unit_cost": float(unit_cost or 0),
                "work_date": work_date_by_wodet.get(target_id),
            })
            result[target_id]["spk_map"][key] = {
                "qty": float(qty or 0),
                "unit": str(unit or "").strip(),
                "name": str(name or "").strip(),
                "minimum_qty": float(minimum_qty or 0),
                "unit_cost": float(unit_cost or 0),
                "cost": float(cost or 0),
                "cost_description": str(cost_description or "").strip(),
            }

        spk_material_nos = sorted({row["item_no"] for row in spk_material_sources if row["item_no"]})
        standard_rows_by_item = {}
        if spk_material_nos:
            cur.execute(f"""
                SELECT d.ITEMNO, s.TGLMULAIBRG, s.TGLSTANDARBRG, s.NOSTANDARBRG, d.NEWCOST
                FROM STANDARBIAYABRG s
                JOIN STANDARBIAYABRGDET d ON d.NOSTANDARBRG = s.NOSTANDARBRG
                WHERE d.ITEMNO IN ({_build_in_clause(spk_material_nos, "VARCHAR(255)")})
                  AND COALESCE(d.NEWCOST, 0) > 0
                ORDER BY d.ITEMNO, s.TGLMULAIBRG DESC, s.TGLSTANDARBRG DESC, s.NOSTANDARBRG DESC
            """, spk_material_nos)
            for material_no, effective_date, standard_date, standard_no, cost in cur.fetchall():
                key = str(material_no or "").strip()
                if key:
                    standard_rows_by_item.setdefault(key, []).append({
                        "effective_date": effective_date or standard_date,
                        "standard_no": str(standard_no or "").strip(),
                        "cost": float(cost or 0),
                    })

        for source in spk_material_sources:
            target_id = source["wodet_id"]
            item_key = source["item_no"]
            material = result.get(target_id, {}).get("spk_map", {}).get(item_key)
            if not material or material.get("cost_description"):
                continue
            unit_cost = float(source.get("unit_cost") or 0)
            work_date = source.get("work_date")
            standard_no = ""
            for standard_row in standard_rows_by_item.get(item_key, []):
                effective_date = standard_row.get("effective_date")
                if work_date and effective_date and str(effective_date) > str(work_date):
                    continue
                if abs(float(standard_row.get("cost") or 0) - unit_cost) < 0.0001:
                    standard_no = standard_row.get("standard_no", "")
                    break
            material["cost_description"] = (
                f"Standarisasi No :{standard_no}" if standard_no else ("HPP Metode FIFO" if unit_cost else "")
            )

        cur.execute(f"""
            SELECT WODETID, SUM(COALESCE(QUANTITY, 0) * COALESCE(STANDARDCOST, 0))
            FROM WODETEXPENSE
            WHERE WODETID IN ({_build_in_clause(wodet_ids)})
            GROUP BY WODETID
        """, wodet_ids)
        for wodet_id, production_cost in cur.fetchall():
            target_id = int(wodet_id or 0)
            if target_id in result:
                result[target_id]["spk_production_cost"] = float(production_cost or 0)

        cur.execute(f"""
            SELECT
                e.WODETID,
                e.DLBORNO,
                COALESCE(MAX(l.DESCRIPTION), MAX(h.DESCRIPTION), e.DLBORNO),
                SUM(COALESCE(e.QUANTITY, 0)),
                MAX(COALESCE(e.STANDARDCOST, 0)),
                SUM(COALESCE(e.QUANTITY, 0) * COALESCE(e.STANDARDCOST, 0)),
                CASE WHEN MAX(h.MOHNO) IS NOT NULL THEN 'Overhead' ELSE 'Tenaga Kerja' END
            FROM WODETEXPENSE e
            LEFT JOIN DLABOR l ON l.DLABORNO = e.DLBORNO
            LEFT JOIN MOH h ON h.MOHNO = e.DLBORNO
            WHERE e.WODETID IN ({_build_in_clause(wodet_ids)})
            GROUP BY e.WODETID, e.DLBORNO
            ORDER BY e.WODETID, e.DLBORNO
        """, wodet_ids)
        for wodet_id, cost_no, description, qty, unit_cost, total_cost, category in cur.fetchall():
            key = str(cost_no or "").strip()
            target_id = int(wodet_id or 0)
            if target_id not in result or not key:
                continue
            result[target_id]["spk_production_map"][key] = {
                "cost_no": key,
                "description": str(description or "").strip(),
                "qty": float(qty or 0),
                "unit_cost": float(unit_cost or 0),
                "cost": float(total_cost or 0),
                "category": str(category or "").strip(),
            }

        in_clause = _build_in_clause(wodet_ids)
        cur.execute(f"""
            SELECT DISTINCT target_wodet_id, item_no, release_no, release_date
            FROM (
                SELECT md.WODETID AS target_wodet_id,
                       md.ITEMNO AS item_no,
                       m.RELEASENO AS release_no,
                       m.RELEASEDATE AS release_date
                FROM MATRLSDET md
                JOIN MATRLS m ON m.ID = md.MATRLSID
                WHERE md.WODETID IN ({in_clause})

                UNION ALL

                SELECT wm.WODETID AS target_wodet_id,
                       md.ITEMNO AS item_no,
                       m.RELEASENO AS release_no,
                       m.RELEASEDATE AS release_date
                FROM MATRLSDET md
                JOIN MATRLS m ON m.ID = md.MATRLSID
                JOIN WODETMAT wm ON wm.ID = md.WODETID
                WHERE wm.WODETID IN ({in_clause})
            ) x
            ORDER BY target_wodet_id, item_no, release_date, release_no
        """, wodet_ids + wodet_ids)
        for wodet_id, item_no, release_no, release_date in cur.fetchall():
            target_id = int(wodet_id or 0)
            material_no = str(item_no or "").strip()
            if target_id not in result or not material_no:
                continue
            documents = result[target_id]["spm_documents_by_material"].setdefault(material_no, [])
            document = {
                "no_spm": str(release_no or "").strip(),
                "tgl_spm": str(release_date) if release_date else "",
            }
            if document not in documents:
                documents.append(document)

        has_spm_itemhist_cost = (
            _table_has_columns(cur, "MATRLSDET", ("ITEMHISTID",))
            and _table_has_columns(cur, "ITEMHIST", ("ITEMHISTID", "COST"))
        )
        has_spm_detail_cost = _table_has_columns(cur, "MATRLSDET", ("COST",))
        spm_cost_join = "LEFT JOIN ITEMHIST ih ON ih.ITEMHISTID = md.ITEMHISTID" if has_spm_itemhist_cost else ""
        if has_spm_itemhist_cost:
            spm_cost_expr = "ABS(COALESCE(ih.COST, 0))"
        elif has_spm_detail_cost:
            spm_cost_expr = "ABS(COALESCE(md.COST, 0))"
        else:
            spm_cost_expr = "0"
        cur.execute(f"""
            SELECT target_wodet_id, item_no, SUM(qty), MAX(unit), MAX(item_name), SUM(actual_cost)
            FROM (
                SELECT md.WODETID AS target_wodet_id,
                       md.ITEMNO AS item_no,
                       md.QUANTITY AS qty,
                       md.UNIT AS unit,
                       i.ITEMDESCRIPTION AS item_name,
                       {spm_cost_expr} AS actual_cost
                FROM MATRLSDET md
                LEFT JOIN ITEM i ON i.ITEMNO = md.ITEMNO
                {spm_cost_join}
                WHERE md.WODETID IN ({in_clause})

                UNION ALL

                SELECT wm.WODETID AS target_wodet_id,
                       md.ITEMNO AS item_no,
                       md.QUANTITY AS qty,
                       md.UNIT AS unit,
                       i.ITEMDESCRIPTION AS item_name,
                       {spm_cost_expr} AS actual_cost
                FROM MATRLSDET md
                JOIN WODETMAT wm ON wm.ID = md.WODETID
                LEFT JOIN ITEM i ON i.ITEMNO = md.ITEMNO
                {spm_cost_join}
                WHERE wm.WODETID IN ({in_clause})
            ) x
            GROUP BY target_wodet_id, item_no
            ORDER BY target_wodet_id, item_no
        """, wodet_ids + wodet_ids)
        for wodet_id, item_no, qty, unit, name, actual_cost in cur.fetchall():
            key = str(item_no or "").strip()
            target_id = int(wodet_id or 0)
            if target_id not in result or not key:
                continue
            result[target_id]["spm_map"][key] = {
                "qty": float(qty or 0),
                "unit": str(unit or "").strip(),
                "name": str(name or "").strip(),
                "cost": float(actual_cost or 0),
            }

    material_nos = sorted({
        material_no
        for maps in result.values()
        for material_no in (
            set(maps["formula_map"]) | set(maps["spk_map"]) | set(maps["spm_map"])
        )
    })
    if material_nos:
        cur.execute(f"""
            SELECT i.ITEMNO, COALESCE(SUM(h.QUANTITY), 0)
            FROM ITEM i
            LEFT JOIN ITEMHIST h ON h.ITEMNO = i.ITEMNO
            WHERE i.ITEMNO IN ({_build_in_clause(material_nos, "VARCHAR(255)")})
            GROUP BY i.ITEMNO
        """, material_nos)
        stock_map = {
            str(item_no or "").strip(): {"quantity": float(qty or 0), "minimum_qty": 0.0}
            for item_no, qty in cur.fetchall()
        }
        cur.execute(f"""
            SELECT ITEMNO, MINIMUMQTY
            FROM ITEM
            WHERE ITEMNO IN ({_build_in_clause(material_nos, "VARCHAR(255)")})
        """, material_nos)
        for item_no, minimum_qty in cur.fetchall():
            key = str(item_no or "").strip()
            if key in stock_map:
                stock_map[key]["minimum_qty"] = float(minimum_qty or 0)
        for maps in result.values():
            maps["stock_map"] = stock_map

    return result


def _sum_wip_gl_amount_for_doc(cur, doc_no):
    doc_no = str(doc_no or "").strip()
    if not doc_no or not _table_exists(cur, "GLHIST") or not _table_has_columns(cur, "GLHIST", ("BASEAMOUNT", "TRANSDESCRIPTION")):
        return None

    glhist_columns = set(_get_table_columns(cur, "GLHIST"))
    joins = []
    account_conditions = []
    if _table_exists(cur, "GLACCNT") and _table_has_columns(cur, "GLACCNT", ("GLACCOUNT", "ACCOUNTNAME")):
        joins.append("LEFT JOIN GLACCNT ga ON ga.GLACCOUNT = gh.GLACCOUNT")
        account_conditions.extend([
            "UPPER(CAST(ga.ACCOUNTNAME AS VARCHAR(255))) CONTAINING 'WIP'",
            "UPPER(CAST(ga.ACCOUNTNAME AS VARCHAR(255))) CONTAINING 'BARANG DALAM PROSES'",
            "UPPER(CAST(ga.ACCOUNTNAME AS VARCHAR(255))) CONTAINING 'PEKERJAAN DALAM PROSES'",
        ])
    if "GLACCOUNT" in glhist_columns:
        account_conditions.append("UPPER(CAST(gh.GLACCOUNT AS VARCHAR(255))) CONTAINING 'WIP'")

    if not account_conditions:
        return None

    doc_conditions = ["UPPER(CAST(gh.TRANSDESCRIPTION AS VARCHAR(255))) CONTAINING UPPER(?)"]
    params = [doc_no]
    if "SOURCE" in glhist_columns:
        doc_conditions.append("UPPER(CAST(gh.SOURCE AS VARCHAR(255))) CONTAINING UPPER(?)")
        params.append(doc_no)
    if "TRANSTYPE" in glhist_columns:
        doc_conditions.append("UPPER(CAST(gh.TRANSTYPE AS VARCHAR(255))) CONTAINING UPPER(?)")
        params.append(doc_no)

    cur.execute(f"""
        SELECT COALESCE(SUM(gh.BASEAMOUNT), 0), COUNT(*)
        FROM GLHIST gh
        {' '.join(joins)}
        WHERE ({' OR '.join(account_conditions)})
          AND ({' OR '.join(doc_conditions)})
    """, params)
    amount, count = cur.fetchone()
    if int(count or 0) == 0:
        return None
    return float(amount or 0)


def _fetch_wip_release_rows_batch(cur, wodet_ids):
    """Fetch WIP release detail once per page, preserving both legacy link paths."""
    wodet_ids = sorted({int(wodet_id) for wodet_id in wodet_ids if wodet_id})
    if not wodet_ids:
        return {}

    has_itemhist_cost = (
        _table_has_columns(cur, "MATRLSDET", ("ITEMHISTID",))
        and _table_has_columns(cur, "ITEMHIST", ("ITEMHISTID", "COST"))
    )
    has_material_release_cost = _table_has_columns(cur, "MATRLSDET", ("COST",))
    valuation_join = "LEFT JOIN ITEMHIST h ON h.ITEMHISTID = md.ITEMHISTID" if has_itemhist_cost else ""
    if has_itemhist_cost:
        valuation_expr = "ABS(COALESCE(h.COST, 0))"
        valuation_source = "FIFO ITEMHIST"
    elif has_material_release_cost:
        valuation_expr = "ABS(COALESCE(md.COST, 0))"
        valuation_source = "Biaya aktual SPM"
    else:
        valuation_expr = "0"
        valuation_source = "Estimasi dari biaya material SPK"

    in_clause = _build_in_clause(wodet_ids)
    cur.execute(f"""
        SELECT target_wodet_id, target_release_no, target_release_date, item_no, SUM(qty), SUM(actual_wip)
        FROM (
            SELECT md.WODETID AS target_wodet_id,
                   m.RELEASENO AS target_release_no,
                   m.RELEASEDATE AS target_release_date,
                   md.ITEMNO AS item_no,
                   md.QUANTITY AS qty,
                   {valuation_expr} AS actual_wip
            FROM MATRLSDET md
            JOIN MATRLS m ON m.ID = md.MATRLSID
            {valuation_join}
            WHERE md.WODETID IN ({in_clause})

            UNION ALL

            SELECT wm.WODETID AS target_wodet_id,
                   m.RELEASENO AS target_release_no,
                   m.RELEASEDATE AS target_release_date,
                   md.ITEMNO AS item_no,
                   md.QUANTITY AS qty,
                   {valuation_expr} AS actual_wip
            FROM MATRLSDET md
            JOIN MATRLS m ON m.ID = md.MATRLSID
            JOIN WODETMAT wm ON wm.ID = md.WODETID
            {valuation_join}
            WHERE wm.WODETID IN ({in_clause})
        ) x
        GROUP BY target_wodet_id, target_release_no, target_release_date, item_no
        ORDER BY target_wodet_id, target_release_date, target_release_no, item_no
    """, wodet_ids + wodet_ids)

    rows_by_wodet = {wodet_id: [] for wodet_id in wodet_ids}
    for wodet_id, release_no, release_date, item_no, qty, actual_wip in cur.fetchall():
        rows_by_wodet.setdefault(int(wodet_id or 0), []).append((
            release_no, release_date, item_no, qty, actual_wip,
        ))
    return {"rows_by_wodet": rows_by_wodet, "valuation_source": valuation_source}


def _build_wip_reconciliation(cur, work_row, maps, production_results, spk_total_cost, spk_production_cost, hpp_per_unit_spk, wip_release_rows=None, wip_valuation_source=None):
    wodet_id = int(work_row.get("wodet_id") or 0)
    no_spk = work_row.get("no_spk", "")
    job_desc = work_row.get("item_name", "")
    uom = work_row.get("uom", "")
    qty_spk = float(work_row.get("qty_spk") or 0)
    qty_hasil = float(work_row.get("qty_hasil_produksi") or 0)
    is_work_order_closed = bool(work_row.get("is_work_order_closed"))
    spk_map = maps.get("spk_map", {})
    material_unit_cost = {
        material_no: (float(material.get("cost") or 0) / float(material.get("qty") or 0))
        for material_no, material in spk_map.items()
        if float(material.get("qty") or 0)
    }

    rows = []
    if wodet_id:
        release_rows_data = wip_release_rows
        valuation_source = wip_valuation_source
        if release_rows_data is None:
            has_itemhist_cost = (
                _table_has_columns(cur, "MATRLSDET", ("ITEMHISTID",))
                and _table_has_columns(cur, "ITEMHIST", ("ITEMHISTID", "COST"))
            )
            has_material_release_cost = _table_has_columns(cur, "MATRLSDET", ("COST",))
            valuation_join = "LEFT JOIN ITEMHIST h ON h.ITEMHISTID = md.ITEMHISTID" if has_itemhist_cost else ""
            if has_itemhist_cost:
                valuation_expr = "ABS(COALESCE(h.COST, 0))"
                valuation_source = "FIFO ITEMHIST"
            elif has_material_release_cost:
                valuation_expr = "ABS(COALESCE(md.COST, 0))"
                valuation_source = "Biaya aktual SPM"
            else:
                valuation_expr = "0"
                valuation_source = "Estimasi dari biaya material SPK"

            cur.execute(f"""
                SELECT target_release_no, target_release_date, item_no, SUM(qty), SUM(actual_wip)
                FROM (
                    SELECT m.RELEASENO AS target_release_no,
                           m.RELEASEDATE AS target_release_date,
                           md.ITEMNO AS item_no,
                           md.QUANTITY AS qty,
                           {valuation_expr} AS actual_wip
                    FROM MATRLSDET md
                    JOIN MATRLS m ON m.ID = md.MATRLSID
                    {valuation_join}
                    WHERE md.WODETID = ?

                    UNION ALL

                    SELECT m.RELEASENO AS target_release_no,
                           m.RELEASEDATE AS target_release_date,
                           md.ITEMNO AS item_no,
                           md.QUANTITY AS qty,
                           {valuation_expr} AS actual_wip
                    FROM MATRLSDET md
                    JOIN MATRLS m ON m.ID = md.MATRLSID
                    JOIN WODETMAT wm ON wm.ID = md.WODETID
                    {valuation_join}
                    WHERE wm.WODETID = ?
                ) x
                GROUP BY target_release_no, target_release_date, item_no
                ORDER BY target_release_date, target_release_no, item_no
            """, [wodet_id, wodet_id])
            release_rows_data = cur.fetchall()

        release_rows = {}
        for release_no, release_date, item_no, qty, actual_wip in release_rows_data:
            release_key = str(release_no or "").strip()
            if not release_key:
                continue
            item_key = str(item_no or "").strip()
            inv_amount = float(qty or 0) * float(material_unit_cost.get(item_key, 0))
            release = release_rows.setdefault(release_key, {
                "no_perintah_kerja": no_spk,
                "pengeluaran_bahan": release_key,
                "produksi_hasil": "",
                "tanggal": str(release_date) if release_date else "",
                "tipe": "Pengeluaran Bahan",
                "desk_pekerjaan": job_desc,
                "total_wip": 0.0,
                "total_wip_inv": 0.0,
                "source": valuation_source,
            })
            release["total_wip"] += float(actual_wip or 0)
            release["total_wip_inv"] += inv_amount

        total_release_inv = sum(float(release.get("total_wip_inv") or 0) for release in release_rows.values())
        target_material_spk = float(maps.get("spk_material_cost") or 0)
        if total_release_inv and target_material_spk:
            for release in release_rows.values():
                release["total_wip_inv"] = release["total_wip_inv"] / total_release_inv * target_material_spk

        for release in release_rows.values():
            if not release["total_wip"] and valuation_source == "Estimasi dari biaya material SPK":
                release["total_wip"] = release["total_wip_inv"]
            release["selisih"] = release["total_wip"] - release["total_wip_inv"]
            rows.append(release)

    for result in production_results or []:
        result_no = str(result.get("no_hasil") or "").strip()
        qty_result = float(result.get("qty") or 0)
        result_total_cost = float(result.get("total_cost") or 0)
        inv_amount = -(result_total_cost if result_total_cost > 0 else qty_result * float(hpp_per_unit_spk or 0))
        rows.append({
            "no_perintah_kerja": no_spk,
            "pengeluaran_bahan": "",
            "produksi_hasil": result_no,
            "tanggal": result.get("tanggal", ""),
            "tipe": "Hasil Produksi",
            "desk_pekerjaan": job_desc,
            "total_wip": inv_amount,
            "total_wip_inv": inv_amount,
            "selisih": 0.0,
            "source": "Biaya hasil produksi" if result_total_cost > 0 else "Estimasi dari HPP/unit SPK",
        })

    if is_work_order_closed and qty_spk > 0 and qty_hasil + 0.0001 < qty_spk:
        rows.append({
            "no_perintah_kerja": no_spk,
            "pengeluaran_bahan": "",
            "produksi_hasil": "",
            "tanggal": "",
            "tipe": "Berhenti Produksi",
            "desk_pekerjaan": job_desc,
            "total_wip": 0.0,
            "total_wip_inv": 0.0,
            "selisih": 0.0,
            "source": "SPK ditutup sebelum qty penuh",
        })

    produced_qty = min(max(qty_hasil, 0), qty_spk) if qty_spk > 0 else max(qty_hasil, 0)
    if produced_qty > 0 and qty_spk > 0 and spk_production_cost:
        inv_amount = float(spk_production_cost or 0)
        rows.append({
            "no_perintah_kerja": no_spk,
            "pengeluaran_bahan": "",
            "produksi_hasil": "",
            "tanggal": "",
            "tipe": "Akhir Periode",
            "desk_pekerjaan": job_desc,
            "total_wip": 0.0,
            "total_wip_inv": inv_amount,
            "selisih": -inv_amount,
            "source": "Biaya produksi SPK",
        })

    totals = {
        "total_wip": sum(float(row.get("total_wip") or 0) for row in rows),
        "total_wip_inv": sum(float(row.get("total_wip_inv") or 0) for row in rows),
    }
    totals["selisih"] = totals["total_wip"] - totals["total_wip_inv"]
    return {"rows": rows, "totals": totals}


def _interesting_status_snapshot(cur, table_name, alias, row_id_column, join_sql, where_sql, params):
    columns = _get_table_columns(cur, table_name)
    interesting = [
        column for column in columns
        if any(token in column for token in ("STATUS", "CLOSE", "CLOSED", "FINISH", "DONE", "STOP", "TUTUP"))
    ]
    select_columns = [row_id_column] + [f"{alias}.{column}" for column in interesting]
    cur.execute(f"""
        SELECT {', '.join(select_columns)}
        {join_sql}
        WHERE {where_sql}
    """, params)
    rows = []
    for raw in cur.fetchall():
        row = {"id": raw[0]}
        for index, column in enumerate(interesting, start=1):
            value = raw[index]
            row[column] = str(value).strip() if value is not None else None
        rows.append(row)
    return {"columns": interesting, "rows": rows}


@app.route("/api/monitoring-formula/debug-status")
@jwt_required()
def api_monitoring_formula_debug_status():
    user = get_current_user()
    if user.get("role") != "admin":
        return jsonify({"message": "Akses ditolak"}), 403
    no_spk = request.args.get("no_spk", "").strip()
    if not no_spk:
        return jsonify({"message": "no_spk wajib diisi"}), 400
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        wo_snapshot = _interesting_status_snapshot(
            cur,
            "WO",
            "w",
            "w.ID",
            "FROM WO w",
            "w.WONO = ?",
            [no_spk],
        )
        wodet_snapshot = _interesting_status_snapshot(
            cur,
            "WODET",
            "det",
            "det.ID",
            "FROM WO w JOIN WODET det ON det.WOID = w.ID",
            "w.WONO = ?",
            [no_spk],
        )
        con.close()
        return jsonify({"no_spk": no_spk, "wo": wo_snapshot, "wodet": wodet_snapshot})
    except Exception as e:
        print(f"Error api_monitoring_formula_debug_status: {e}")
        return jsonify({"message": str(e)}), 500


@app.route("/api/monitoring-formula/products")
@jwt_required()
def api_monitoring_formula_products():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    con = None
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        product_expr = _monitoring_formula_product_expr(cur)
        cur.execute(f"""
            SELECT DISTINCT {product_expr} AS PRODUCT
            FROM ITEM i
            WHERE {product_expr} IS NOT NULL AND {product_expr} <> ''
              AND EXISTS (SELECT 1 FROM WODET det WHERE det.ITEMNO = i.ITEMNO)
            ORDER BY 1
        """)
        return jsonify({"data": [row[0].strip() for row in cur.fetchall()]})
    except Exception as e:
        print(f"Error api_monitoring_formula_products: {e}")
        return jsonify({"data": [], "error": str(e)}), 500
    finally:
        if con is not None:
            con.close()


def _ensure_monitoring_formula_remarks_table():
    con = connect_dashboard_db()
    cur = con.cursor()
    if DASHBOARD_DB_KIND == "postgres":
        cur.execute("""
            CREATE TABLE IF NOT EXISTS monitoring_formula_remarks (
                wodet_id BIGINT PRIMARY KEY,
                remarks TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by TEXT
            )
        """)
    else:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS monitoring_formula_remarks (
                wodet_id INTEGER PRIMARY KEY,
                remarks TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by TEXT
            )
        """)
    con.commit()
    con.close()


def _get_monitoring_formula_remarks(wodet_ids):
    ids = sorted({int(value) for value in wodet_ids if value})
    if not ids:
        return {}
    _ensure_monitoring_formula_remarks_table()
    con = connect_dashboard_db()
    cur = con.cursor()
    result = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        cur.execute(
            f"SELECT wodet_id, remarks FROM monitoring_formula_remarks WHERE wodet_id IN ({placeholders})",
            chunk,
        )
        result.update({int(row[0]): row[1] for row in cur.fetchall()})
    con.close()
    return result


@app.route("/api/monitoring-formula/<int:wodet_id>/remarks", methods=["PUT"])
@jwt_required()
def api_monitoring_formula_remarks(wodet_id):
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    if wodet_id < 1:
        return jsonify({"message": "ID SPK tidak valid"}), 400
    payload = request.get_json(silent=True) or {}
    remarks = payload.get("remarks", "")
    if not isinstance(remarks, str):
        return jsonify({"message": "Remarks harus berupa teks"}), 400
    remarks = remarks.strip()
    if len(remarks) > 1000:
        return jsonify({"message": "Remarks maksimal 1000 karakter"}), 400

    user = get_current_user()
    _ensure_monitoring_formula_remarks_table()
    con = connect_dashboard_db()
    cur = con.cursor()
    if DASHBOARD_DB_KIND == "postgres":
        cur.execute("""
            INSERT INTO monitoring_formula_remarks (wodet_id, remarks, updated_at, updated_by)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT (wodet_id) DO UPDATE SET
                remarks = EXCLUDED.remarks,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = EXCLUDED.updated_by
        """, (wodet_id, remarks, user.get("username", "")))
    else:
        cur.execute("""
            INSERT INTO monitoring_formula_remarks (wodet_id, remarks, updated_at, updated_by)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(wodet_id) DO UPDATE SET
                remarks = excluded.remarks,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = excluded.updated_by
        """, (wodet_id, remarks, user.get("username", "")))
    con.commit()
    con.close()
    audit_current_user(
        "update", "monitoring_formula",
        description=f"Memperbarui remarks Monitoring Formula untuk WODET {wodet_id}",
    )
    return jsonify({"wodet_id": wodet_id, "remarks": remarks})


@app.route("/api/monitoring-formula")
@jwt_required()
def api_monitoring_formula():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        status = request.args.get("status", "").strip()
        wodet_id_filter = request.args.get("wodet_id", "").strip()
        wodet_ids_raw = request.args.get("wodet_ids", "").strip()
        wodet_ids_filter = []
        if wodet_ids_raw:
            try:
                wodet_ids_filter = list(dict.fromkeys(int(value.strip()) for value in wodet_ids_raw.split(",")))
            except ValueError:
                return jsonify({"message": "wodet_ids harus berisi angka dipisahkan koma"}), 400
            if not wodet_ids_filter or len(wodet_ids_filter) > 200 or any(value <= 0 for value in wodet_ids_filter):
                return jsonify({"message": "wodet_ids maksimal 200 ID positif"}), 400
        no_spk_filter = request.args.get("no_spk", "").strip()
        product_filter = request.args.get("product", "").strip()
        sort_by = request.args.get("sort_by", "").strip()
        sort_order = request.args.get("sort_order", "").strip().lower()
        offset = int(request.args.get("offset", 0))
        requested_limit = int(request.args.get("limit", 10))
        qty_only = request.args.get("qty_only", "").lower() in ("1", "true", "yes")
        include_wip = request.args.get("include_wip", "").lower() in ("1", "true", "yes")
        skip_count = request.args.get("skip_count", "").lower() in ("1", "true", "yes")
        bulk_export = request.args.get("bulk_export", "").lower() in ("1", "true", "yes")
        max_limit = 200 if wodet_ids_filter else (500 if no_spk_filter else (250 if bulk_export else (50 if skip_count else 10)))
        limit = max(1, min(requested_limit, max_limit)) if not search else max(1, requested_limit)
        query_limit = limit + 1 if skip_count else limit
        sort_fields = {
            "wodet_id": "det.ID", "no_barang": "det.ITEMNO",
            "nama_barang": "COALESCE(i.ITEMDESCRIPTION, det.JOBDESCRIPTION)",
            "qty_spk": "det.QUANTITY", "keterangan": "det.JOBDESCRIPTION",
            "uom": "det.UNIT",
        }
        result_sort_fields = {
            "wodet_id": "p.WODET_ID", "no_barang": "p.ITEMNO",
            "nama_barang": "p.ITEM_NAME", "qty_spk": "p.QUANTITY",
            "keterangan": "p.JOBDESCRIPTION", "uom": "p.UNIT",
        }
        direction = "DESC" if sort_order in ("desc", "descend") else "ASC"
        order_sql = f"{sort_fields[sort_by]} {direction}, det.ID" if sort_by in sort_fields else "w.WODATE DESC, w.WONO, det.ITEMNO"
        result_order_sql = f"{result_sort_fields[sort_by]} {direction}, p.WODET_ID" if sort_by in result_sort_fields else "p.WODATE DESC, p.WONO, p.ITEMNO"

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        product_code_expr = _monitoring_formula_product_expr(cur)
        where_sql, params_where = _monitoring_formula_where_clause(
            search, date_from, date_to, wodet_id_filter, no_spk_filter,
            product=product_filter,
            product_expr=_monitoring_formula_product_expr(cur) if product_filter else "CAST('' AS VARCHAR(255))",
            wodet_ids=wodet_ids_filter,
        )
        wodet_columns = set(_get_table_columns(cur, "WODET"))
        def _truthy_sql_expr(alias, column):
            return f"UPPER(TRIM(CAST({alias}.{column} AS VARCHAR(20)))) NOT IN ('', '0', 'N', 'NO', 'F', 'FALSE')"

        wodet_closed_columns = [
            column for column in (
                "CLOSED", "ISCLOSED", "IS_CLOSED", "CLOSE", "CLOSEDMANUAL",
                "STOPPED", "ISSTOPPED", "IS_STOPPED", "FINISHED", "ISFINISHED",
                "ISFINISH", "DONE", "ISDONE", "IS_DONE", "DITUTUP",
                "STOPPRODUCTION", "STOP_PRODUCTION", "STOPPROD", "STOP_PROD",
            )
            if column in wodet_columns
        ]
        wo_columns = set(_get_table_columns(cur, "WO"))
        wo_closed_columns = [
            column for column in (
                "CLOSED", "ISCLOSED", "IS_CLOSED", "CLOSE", "CLOSEDMANUAL",
                "STOPPED", "ISSTOPPED", "IS_STOPPED", "FINISHED", "ISFINISHED",
                "ISFINISH", "DONE", "ISDONE", "IS_DONE", "DITUTUP",
                "STOPPRODUCTION", "STOP_PRODUCTION", "STOPPROD", "STOP_PROD",
            )
            if column in wo_columns
        ]
        wodet_closed_conditions = ["COALESCE(det.STATUS, 0) IN (1, 2)"]
        if "STATUS" in wo_columns:
            wodet_closed_conditions.extend([
                "UPPER(TRIM(CAST(w.STATUS AS VARCHAR(50)))) CONTAINING 'DITUTUP'",
                "UPPER(TRIM(CAST(w.STATUS AS VARCHAR(50)))) CONTAINING 'CLOSED'",
                "UPPER(TRIM(CAST(w.STATUS AS VARCHAR(50)))) CONTAINING 'SELESAI'",
                "TRIM(CAST(w.STATUS AS VARCHAR(50))) IN ('2', '3')",
            ])
        wodet_closed_conditions.extend(_truthy_sql_expr("det", column) for column in wodet_closed_columns)
        wodet_closed_conditions.extend(_truthy_sql_expr("w", column) for column in wo_closed_columns)
        wodet_closed_expr = f"CASE WHEN {' OR '.join(wodet_closed_conditions)} THEN 1 ELSE 0 END"

        total_rows = None
        if not skip_count:
            cur.execute(f"""
                SELECT COUNT(*)
                FROM WO w
                JOIN WODET det ON det.WOID = w.ID
                LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
                LEFT JOIN SO so ON so.SOID = det.SOID
                WHERE {where_sql}
            """, params_where)
            total_rows = int(cur.fetchone()[0] or 0)

        cur.execute(f"""
            WITH
            page_rows AS (
                SELECT FIRST ? SKIP ?
                    det.ID AS WODET_ID,
                    w.WONO,
                    w.WODATE,
                    det.ITEMNO,
                    COALESCE(i.ITEMDESCRIPTION, det.JOBDESCRIPTION) AS ITEM_NAME,
                    {product_code_expr} AS PRODUCT_CODE,
                    det.QUANTITY,
                    det.UNIT,
                    so.SONO,
                    so.PONO,
                    det.STATUS AS WODET_STATUS,
                    {wodet_closed_expr} AS IS_WORK_ORDER_CLOSED,
                    det.JOBDESCRIPTION,
                    det.SOID AS SO_ID,
                    (SELECT FIRST 1 sd.UNITPRICE
                     FROM SODET sd
                     WHERE sd.SOID = det.SOID AND sd.ITEMNO = det.ITEMNO
                     ORDER BY sd.SEQ) AS SALES_UNIT_PRICE,
                    (SELECT FIRST 1 sd.DISCPC
                     FROM SODET sd
                     WHERE sd.SOID = det.SOID AND sd.ITEMNO = det.ITEMNO
                     ORDER BY sd.SEQ) AS SALES_DISC_PCT,
                    det.ITEMRESERVED8 AS TGL_QC,
                    det.ITEMRESERVED9 AS STATUS_QC,
                    det.ITEMRESERVED10 AS PROGRESS_QC,
                    det.ITEMRESERVED1 AS SPK_NOTE,
                    det.NOJOB AS NO_JOB
                FROM WO w
                JOIN WODET det ON det.WOID = w.ID
                LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
                LEFT JOIN SO so ON so.SOID = det.SOID
                WHERE {where_sql}
                ORDER BY {order_sql}
            ),
            result_agg AS (
                SELECT
                    prd.WODETID,
                    MAX(pr.RESULTDATE) AS TGL_SELESAI,
                    SUM(COALESCE(prd.QUANTITY, 0)) AS TOTAL_QTY_HASIL
                FROM PRODRESULTDET prd
                JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
                JOIN page_rows p ON p.WODET_ID = prd.WODETID
                GROUP BY prd.WODETID
            ),
            mat_agg AS (
                SELECT
                    wdm.WODETID,
                    SUM(wdm.QUANTITY) AS TOTAL_MAT_PLAN,
                    SUM(COALESCE(wdm.QTYTAKEN, 0)) AS TOTAL_QTYTAKEN
                FROM WODETMAT wdm
                JOIN page_rows p ON p.WODET_ID = wdm.WODETID
                GROUP BY wdm.WODETID
            ),
            release_by_material AS (
                SELECT
                    wdm.WODETID,
                    SUM(md.QUANTITY) AS TOTAL_MAT_KELUAR
                FROM WODETMAT wdm
                JOIN page_rows p ON p.WODET_ID = wdm.WODETID
                JOIN MATRLSDET md ON md.WODETID = wdm.ID
                GROUP BY wdm.WODETID
            ),
            release_by_wodet AS (
                SELECT
                    md.WODETID,
                    SUM(md.QUANTITY) AS TOTAL_MAT_KELUAR
                FROM MATRLSDET md
                JOIN page_rows p ON p.WODET_ID = md.WODETID
                GROUP BY md.WODETID
            )
            SELECT
                p.WODET_ID,
                p.WONO,
                p.WODATE,
                p.ITEMNO,
                p.ITEM_NAME,
                p.QUANTITY,
                p.UNIT,
                p.SONO,
                p.PONO,
                ra.TGL_SELESAI,
                ra.TOTAL_QTY_HASIL,
                ma.TOTAL_MAT_PLAN,
                ma.TOTAL_QTYTAKEN,
                COALESCE(rbm.TOTAL_MAT_KELUAR, rbw.TOTAL_MAT_KELUAR, 0) AS TOTAL_MAT_KELUAR
                ,p.WODET_STATUS,
                p.IS_WORK_ORDER_CLOSED,
                p.JOBDESCRIPTION,
                p.PRODUCT_CODE,
                p.SALES_UNIT_PRICE,
                p.SALES_DISC_PCT,
                p.TGL_QC,
                p.STATUS_QC,
                p.PROGRESS_QC,
                p.SO_ID,
                p.SPK_NOTE,
                p.NO_JOB
            FROM page_rows p
            LEFT JOIN result_agg ra           ON ra.WODETID  = p.WODET_ID
            LEFT JOIN mat_agg ma              ON ma.WODETID  = p.WODET_ID
            LEFT JOIN release_by_material rbm ON rbm.WODETID = p.WODET_ID
            LEFT JOIN release_by_wodet rbw    ON rbw.WODETID = p.WODET_ID
            ORDER BY {result_order_sql}
        """, [query_limit, offset] + params_where)

        work_rows = []
        for row in cur.fetchall():
            qty_spk = float(row[5] or 0)
            total_qty_hasil = float(row[10] or 0)
            total_mat_plan = float(row[11] or 0)
            total_qtytaken = float(row[12] or 0)
            total_keluar = float(row[13] or 0)
            wodet_status = int(row[14] or 0)
            is_work_order_closed = bool(int(row[15] or 0))
            sales_unit_price = float(row[18]) if row[18] is not None else None
            sales_disc_pct = float(row[19] or 0)
            total_processed = max(total_qtytaken, total_keluar)
            material_progress = round(min((total_processed / total_mat_plan) * 100, 100.0), 1) if total_mat_plan > 0 else 0.0
            is_partial_closed_by_progress = (
                material_progress >= 100
                and total_qty_hasil > 0
                and qty_spk > 0
                and total_qty_hasil + 0.0001 < qty_spk
            )
            is_work_order_closed = is_work_order_closed or is_partial_closed_by_progress
            is_production_done = qty_spk <= 0 or total_qty_hasil + 0.0001 >= qty_spk or is_work_order_closed
            production_progress = (
                100.0 if is_work_order_closed and total_qty_hasil > 0
                else round(min((total_qty_hasil / qty_spk) * 100, 100.0), 1) if qty_spk > 0
                else (100.0 if total_qty_hasil > 0 else 0.0)
            )
            tgl_selesai = str(row[9]) if row[9] and is_production_done else ""
            if is_production_done and total_qty_hasil > 0:
                production_status = "Selesai"
            elif total_qty_hasil > 0 or material_progress > 0:
                production_status = "In Progress"
            else:
                production_status = "Belum Mulai"
            work_rows.append({
                "wodet_id": int(row[0] or 0),
                "no_spk": str(row[1] or "").strip(),
                "tanggal": str(row[2]) if row[2] else "",
                "item_no": str(row[3] or "").strip(),
                "item_name": str(row[4] or "").strip(),
                "qty_spk": qty_spk,
                "uom": str(row[6] or "").strip(),
                "no_pesanan": str(row[7] or "").strip(),
                "no_po": str(row[8] or "").strip(),
                "tgl_selesai": tgl_selesai,
                "qty_hasil_produksi": total_qty_hasil,
                "production_progress": production_progress,
                "total_mat_plan": total_mat_plan,
                "total_mat_keluar": total_processed,
                "material_progress": material_progress,
                "production_status": production_status,
                "wodet_status": wodet_status,
                "is_work_order_closed": is_work_order_closed,
                "keterangan": str(row[16] or "").strip(),
                "product_code": str(row[17] or "").strip(),
                "sales_unit_price": sales_unit_price,
                "sales_total": (
                    sales_unit_price * qty_spk * (1 - sales_disc_pct / 100)
                    if sales_unit_price is not None else None
                ),
                "sales_price_source": f"Sales Order {str(row[7] or '').strip()}" if row[7] else "Tidak Ada SO",
                "tgl_qc": str(row[20] or "").strip(),
                "status_qc": str(row[21] or "").strip(),
                "progress_qc": str(row[22] or "").strip(),
                "so_id": int(row[23] or 0),
                "spk_note": str(row[24] or "").strip(),
                "no_job": str(row[25] or "").strip(),
                "qty_berhenti_produksi": max(qty_spk - total_qty_hasil, 0) if is_work_order_closed else 0.0,
            })

        if status:
            work_rows = [row for row in work_rows if row.get("production_status") == status]

        has_more = skip_count and len(work_rows) > limit
        if skip_count:
            work_rows = work_rows[:limit]
            total_rows = offset + len(work_rows) + (1 if has_more else 0)

        invoice_documents_map = {}
        so_ids = sorted({row["so_id"] for row in work_rows if row.get("so_id")})
        if so_ids:
            cur.execute(f"""
                SELECT DISTINCT det.SOID, det.ITEMNO, inv.INVOICENO, inv.INVOICEDATE
                FROM ARINV do_doc
                JOIN ARINVDET det ON det.ARINVOICEID = do_doc.ARINVOICEID
                JOIN ARINV inv
                  ON inv.CUSTOMERID = do_doc.CUSTOMERID
                 AND inv.PURCHASEORDERNO = do_doc.PURCHASEORDERNO
                WHERE det.SOID IN ({_build_in_clause(so_ids)})
                  AND do_doc.DELIVERYORDER = 1
                  AND do_doc.INVOICETYPE = 1
                  AND inv.GETFROMDO = 1
                  AND inv.INVOICETYPE = 1
                  AND (inv.ISDP IS NULL OR inv.ISDP = 0)
                ORDER BY det.SOID, det.ITEMNO, inv.INVOICEDATE, inv.INVOICENO
            """, so_ids)
            for so_id, item_no, invoice_no, invoice_date in cur.fetchall():
                key = (int(so_id or 0), str(item_no or "").strip())
                document = {
                    "no_faktur": str(invoice_no or "").strip(),
                    "tgl_faktur": str(invoice_date)[:10] if invoice_date else "",
                }
                documents = invoice_documents_map.setdefault(key, [])
                if document not in documents:
                    documents.append(document)

        production_results_map = {row["wodet_id"]: [] for row in work_rows}
        wodet_ids = [row["wodet_id"] for row in work_rows if row["wodet_id"]]
        if wodet_ids:
            cur.execute(f"""
                SELECT
                    prd.WODETID,
                    pr.RESULTNO,
                    pr.RESULTDATE,
                    prd.QUANTITY,
                    prd.UNIT,
                    prd.COST,
                    prd.PORTION
                FROM PRODRESULTDET prd
                JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
                WHERE prd.WODETID IN ({_build_in_clause(wodet_ids)})
                ORDER BY pr.RESULTDATE, pr.RESULTNO, prd.ID
            """, wodet_ids)
            for prod_row in cur.fetchall():
                target_wodet_id = int(prod_row[0] or 0)
                production_results_map.setdefault(target_wodet_id, []).append({
                    "no_hasil": str(prod_row[1] or "").strip(),
                    "tanggal": str(prod_row[2]) if prod_row[2] else "",
                    "qty": float(prod_row[3] or 0),
                    "unit": str(prod_row[4] or "").strip(),
                    "unit_cost": float(prod_row[5] or 0),
                    "portion": float(prod_row[6] or 0),
                    "total_cost": float(prod_row[3] or 0) * float(prod_row[5] or 0),
                })

        material_maps = _fetch_material_maps_batch(cur, work_rows)
        wip_release_data = (
            _fetch_wip_release_rows_batch(cur, wodet_ids)
            if include_wip and wodet_ids
            else {"rows_by_wodet": {}, "valuation_source": None}
        )
        try:
            material_qty_snapshots = {} if bulk_export else _record_spk_material_qty_snapshots(material_maps)
        except Exception as snapshot_error:
            app.logger.exception("Gagal mencatat riwayat Qty material SPK: %s", snapshot_error)
            material_qty_snapshots = {}
        data = []
        for row in work_rows:
            wodet_id = row["wodet_id"]
            maps = material_maps.get(wodet_id, {})
            no_formula = maps.get("no_formula", "")
            formula_map = maps.get("formula_map", {})
            spk_map = maps.get("spk_map", {})
            spm_map = maps.get("spm_map", {})
            stock_map = maps.get("stock_map", {})
            formula_production_map = maps.get("formula_production_map", {})
            spk_production_map = maps.get("spk_production_map", {})
            formula_material_cost = 0.0
            formula_production_cost = 0.0
            formula_total_cost = 0.0
            spk_material_cost = 0.0
            spk_production_cost = 0.0
            spk_total_cost = 0.0
            material_nos = sorted(set(formula_map) | set(spk_map) | set(spm_map))
            materials = []
            stock_shortage_count = 0
            stock_checked_count = 0
            for material_no in material_nos:
                formula = formula_map.get(material_no)
                spk = spk_map.get(material_no)
                spm = spm_map.get(material_no)
                formula_qty = formula.get("qty") if formula else None
                spk_qty = spk.get("qty") if spk else None
                spm_qty = spm.get("qty") if spm else None
                required_qty = spk_qty if spk_qty is not None else formula_qty
                stock_info = stock_map.get(material_no) or {}
                stock_qty = stock_info.get("quantity") if isinstance(stock_info, dict) else stock_info
                minimum_qty = stock_info.get("minimum_qty") if isinstance(stock_info, dict) else None
                if minimum_qty is None:
                    minimum_qty = spk.get("minimum_qty") if spk else 0
                shortage_qty = None
                stock_status = "Tidak Dicek"
                if stock_qty is not None and required_qty is not None:
                    stock_checked_count += 1
                    shortage_qty = max(float(required_qty or 0) - float(stock_qty or 0), 0)
                    if shortage_qty > 0:
                        stock_shortage_count += 1
                        stock_status = "Kurang"
                    else:
                        stock_status = "Aman"
                _, spk_spm_status = _material_status(formula_qty, spk_qty, spm_qty)
                info = formula or spk or spm or {}
                spm_documents = maps.get("spm_documents_by_material", {}).get(material_no, [])
                formula_cost_for_spk_qty = (
                    float(formula.get("cost") or 0) * (float(row["qty_spk"] or 0) / float(maps.get("qty_build") or 1))
                ) if formula else None
                formula_qty_for_spk_qty = (
                    float(formula.get("qty") or 0) * (float(row["qty_spk"] or 0) / float(maps.get("qty_build") or 1))
                ) if formula else None
                spk_cost_value = float(spk.get("cost") or 0) if spk else None
                qty_snapshot = material_qty_snapshots.get((wodet_id, material_no), {})
                materials.append({
                    "material_no": material_no,
                    "material_name": info.get("name", ""),
                    "no_spm": ", ".join(dict.fromkeys(
                        document.get("no_spm", "") for document in spm_documents if document.get("no_spm")
                    )),
                    "tgl_spm": ", ".join(dict.fromkeys(
                        document.get("tgl_spm", "")[:10] for document in spm_documents if document.get("tgl_spm")
                    )),
                    "material_source": _source_label(
                        ("Formula", formula is not None),
                        ("SPK", spk is not None),
                        ("SPM", spm is not None),
                    ),
                    "comparison_status": _comparison_status(formula_qty_for_spk_qty, spk_qty, spm_qty),
                    "formula_qty": formula_qty,
                    "formula_qty_for_spk_qty": formula_qty_for_spk_qty,
                    "spk_qty": spk_qty,
                    "previous_spk_qty": qty_snapshot.get("previous_qty"),
                    "spk_qty_changed_at": qty_snapshot.get("changed_at"),
                    "spk_qty_history": qty_snapshot.get("history", []),
                    "spm_qty": spm_qty,
                    "spm_cost": float(spm.get("cost") or 0) if spm else None,
                    "formula_cost": float(formula.get("cost") or 0) if formula else None,
                    "formula_cost_for_spk_qty": formula_cost_for_spk_qty,
                    "formula_cost_estimated": bool(formula.get("cost_estimated")) if formula else False,
                    "spk_cost": spk_cost_value,
                    "material_cost_diff": spk_cost_value - formula_cost_for_spk_qty if formula_cost_for_spk_qty is not None and spk_cost_value is not None else None,
                    "required_qty": required_qty,
                    "stock_qty": stock_qty,
                    "minimum_qty": minimum_qty,
                    "shortage_qty": shortage_qty,
                    "stock_status": stock_status,
                    "cost_description": spk.get("cost_description", "") if spk else "",
                    "unit": info.get("unit", ""),
                    "formula_spk_status": _material_status(formula_qty_for_spk_qty, spk_qty, spm_qty)[0],
                    "spk_spm_status": spk_spm_status,
                })
            production_nos = sorted(set(formula_production_map) | set(spk_production_map))
            production_details = []
            for cost_no in production_nos:
                formula_prod = formula_production_map.get(cost_no)
                spk_prod = spk_production_map.get(cost_no)
                info = formula_prod or spk_prod or {}
                formula_prod_cost = float(formula_prod.get("cost") or 0) if formula_prod else None
                formula_prod_qty_for_spk_qty = (
                    float(formula_prod.get("qty") or 0) * (float(row["qty_spk"] or 0) / float(maps.get("qty_build") or 1))
                ) if formula_prod else None
                formula_prod_cost_for_spk_qty = (
                    float(formula_prod.get("cost") or 0) * (float(row["qty_spk"] or 0) / float(maps.get("qty_build") or 1))
                ) if formula_prod else None
                spk_prod_cost = float(spk_prod.get("cost") or 0) if spk_prod else None
                production_details.append({
                    "cost_no": cost_no,
                    "cost_source": _source_label(
                        ("Formula", formula_prod is not None),
                        ("SPK", spk_prod is not None),
                    ),
                    "comparison_status": _comparison_status(
                        formula_prod_qty_for_spk_qty,
                        spk_prod.get("qty") if spk_prod else None,
                    ),
                    "description": info.get("description", ""),
                    "category": info.get("category", ""),
                    "formula_qty": formula_prod.get("qty") if formula_prod else None,
                    "formula_qty_for_spk_qty": formula_prod_qty_for_spk_qty,
                    "spk_qty": spk_prod.get("qty") if spk_prod else None,
                    "formula_unit_cost": formula_prod.get("unit_cost") if formula_prod else None,
                    "spk_unit_cost": spk_prod.get("unit_cost") if spk_prod else None,
                    "formula_cost": formula_prod_cost if formula_prod_cost is not None else None,
                    "formula_cost_for_spk_qty": formula_prod_cost_for_spk_qty,
                    "spk_cost": spk_prod_cost if spk_prod_cost is not None else None,
                    "production_cost_diff": spk_prod_cost - formula_prod_cost_for_spk_qty if formula_prod_cost_for_spk_qty is not None and spk_prod_cost is not None else None,
                })
            formula_material_cost = sum(float(item.get("formula_cost_for_spk_qty") or 0) for item in materials)
            formula_material_cost_for_spk_qty = sum(float(item.get("formula_cost_for_spk_qty") or 0) for item in materials)
            spm_numbers = list(dict.fromkeys(
                value.strip()
                for material in materials
                for value in str(material.get("no_spm") or "").split(",")
                if value.strip()
            ))
            spm_dates = list(dict.fromkeys(
                value.strip()
                for material in materials
                for value in str(material.get("tgl_spm") or "").split(",")
                if value.strip()
            ))
            spm_cost_values = [item.get("spm_cost") for item in materials if item.get("spm_cost") is not None]
            spm_material_cost = sum(float(value or 0) for value in spm_cost_values) if spm_cost_values else None
            spk_material_cost = sum(float(item.get("spk_cost") or 0) for item in materials)
            formula_production_cost = sum(float(item.get("formula_cost_for_spk_qty") or 0) for item in production_details)
            spk_production_cost = sum(float(item.get("spk_cost") or 0) for item in production_details)
            formula_total_cost = formula_material_cost + formula_production_cost
            spk_total_cost = spk_material_cost + spk_production_cost
            qty_hasil_produksi = float(row["qty_hasil_produksi"] or 0)
            qty_spk = float(row["qty_spk"] or 0)
            hpp_total_actual = spk_total_cost if qty_hasil_produksi > 0 else 0.0
            hpp_per_unit = hpp_total_actual / qty_hasil_produksi if qty_hasil_produksi > 0 else 0.0
            hpp_per_unit_spk = spk_total_cost / qty_spk if qty_spk > 0 else 0.0
            hpp_status = "Final" if row["production_status"] == "Selesai" and qty_hasil_produksi > 0 else ("Estimasi" if qty_hasil_produksi > 0 else "Belum Ada")
            wip_reconciliation = (
                _build_wip_reconciliation(
                    cur,
                    row,
                    maps,
                    production_results_map.get(wodet_id, []),
                    spk_total_cost,
                    spk_production_cost,
                    hpp_per_unit_spk,
                    wip_release_rows=wip_release_data["rows_by_wodet"].get(wodet_id, []),
                    wip_valuation_source=wip_release_data["valuation_source"],
                )
                if include_wip
                else {"rows": [], "totals": {"total_wip": 0.0, "total_wip_inv": 0.0, "selisih": 0.0}}
            )
            if stock_checked_count == 0:
                material_stock_status = "Tidak Dicek"
            elif stock_shortage_count > 0:
                material_stock_status = "Kurang"
            else:
                material_stock_status = "Aman"

            data.append({
                "wodet_id": wodet_id,
                "no_spk": row["no_spk"],
                "tanggal": row["tanggal"],
                "product_code": row["product_code"],
                "no_barang": row["item_no"],
                "nama_barang": row["item_name"],
                "qty_spk": row["qty_spk"],
                "keterangan": row["keterangan"],
                "spk_note": row["spk_note"],
                "no_job": row["no_job"],
                "uom": row["uom"],
                "no_pesanan": row["no_pesanan"],
                "no_po": row["no_po"],
                "sales_unit_price": row["sales_unit_price"],
                "sales_total": row["sales_total"],
                "sales_price_source": row["sales_price_source"],
                "no_faktur": ", ".join(dict.fromkeys(
                    document["no_faktur"]
                    for document in invoice_documents_map.get((row["so_id"], row["item_no"]), [])
                    if document["no_faktur"]
                )),
                "tgl_faktur": ", ".join(dict.fromkeys(
                    document["tgl_faktur"]
                    for document in invoice_documents_map.get((row["so_id"], row["item_no"]), [])
                    if document["tgl_faktur"]
                )),
                "tgl_qc": row["tgl_qc"],
                "status_qc": row["status_qc"],
                "progress_qc": row["progress_qc"],
                "tgl_selesai": row["tgl_selesai"],
                "qty_hasil_produksi": row["qty_hasil_produksi"],
                "qty_berhenti_produksi": row["qty_berhenti_produksi"],
                "production_progress": row["production_progress"],
                "production_results": production_results_map.get(wodet_id, []),
                "total_mat_plan": row["total_mat_plan"],
                "total_mat_keluar": row["total_mat_keluar"],
                "material_progress": row["material_progress"],
                "production_status": row["production_status"],
                "no_formula": no_formula,
                "no_spm": ", ".join(spm_numbers),
                "tgl_spm": ", ".join(spm_dates),
                "formula_material_count": len(formula_map),
                "spk_material_count": len(spk_map),
                "spm_material_count": len(spm_map),
                "formula_material_cost": formula_material_cost,
                "formula_production_cost": formula_production_cost,
                "formula_total_cost": formula_total_cost,
                "spm_material_cost": spm_material_cost,
                "spk_material_cost": spk_material_cost,
                "spk_production_cost": spk_production_cost,
                "spk_total_cost": spk_total_cost,
                "hpp_total_actual": hpp_total_actual,
                "hpp_per_unit": hpp_per_unit,
                "hpp_per_unit_spk": hpp_per_unit_spk,
                "hpp_status": hpp_status,
                "material_cost_diff": spk_material_cost - formula_material_cost_for_spk_qty,
                "production_cost_diff": spk_production_cost - formula_production_cost,
                "total_cost_diff": spk_total_cost - formula_total_cost,
                "formula_vs_spk_status": _formula_spk_status_from_materials(materials),
                "spk_vs_spm_status": _compare_material_map(spk_map, spm_map, missing_label="Belum Ditarik", extra_label="Tambahan SPM"),
                "material_stock_status": material_stock_status,
                "material_stock_shortage_count": stock_shortage_count,
                "wip_reconciliation": wip_reconciliation,
                "materials": materials,
                "production_details": production_details,
            })

        remarks_by_wodet = _get_monitoring_formula_remarks(
            item.get("wodet_id") for item in data
        )
        for item in data:
            item["remarks"] = remarks_by_wodet.get(int(item.get("wodet_id") or 0), "")

        if qty_only:
            money_keys = {
                "formula_material_cost", "formula_production_cost", "formula_total_cost",
                "spk_material_cost", "spk_production_cost", "spk_total_cost",
                "hpp_total_actual", "hpp_per_unit", "hpp_per_unit_spk",
                "material_cost_diff", "production_cost_diff", "total_cost_diff",
                "formula_cost", "formula_cost_for_spk_qty", "spk_cost",
                "formula_unit_cost", "spk_unit_cost", "unit_cost", "total_cost",
                "cost_description", "wip_reconciliation",
            }
            for item in data:
                for key in money_keys:
                    item.pop(key, None)
                item["materials"] = [
                    {key: value for key, value in material.items() if key not in money_keys}
                    for material in item.get("materials", [])
                ]
                item["production_details"] = [
                    {key: value for key, value in production.items() if key not in money_keys}
                    for production in item.get("production_details", [])
                ]
                item["production_results"] = [
                    {key: value for key, value in result.items() if key not in money_keys}
                    for result in item.get("production_results", [])
                ]

        con.close()
        return jsonify({
            "data": filter_record_columns("monitoring_formula", data),
            "total": total_rows,
        })
    except Exception as e:
        print(f"Error api_monitoring_formula: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)}), 500


QC_MANUAL_FIELDS = (
    "tahun", "bulan", "tanggal", "eksternal_internal",
    "category_product", "department", "qty_produksi", "qty_cek", "hasil_ok", "hasil_ng",
    "ok_pct", "ng_pct", "non_cek_pct", "ng_visual", "ng_dimensional",
    "ng_material", "ng_marking", "checked_by", "assessment_by", "qc_method",
    "dept_assessment", "ng_assessment_pct", "qty_prod_vs_order_status",
    "qty_prod_vs_check_status", "qc_status", "note_admin", "catatan",
    "no_fpk", "tgl_fpk", "catatan_qc", "catatan_approval",
    "made_by", "approved_by", "dept_approved",
    "kategori_produk_hydrotest", "bentuk_barang_hydrotest", "design_pressure",
    "hydro_test_bar", "pneumatic_test_report_bar", "qty_cek2",
    "qty_ok_hydrotest", "qty_ng_hydrotest", "qty_repair_reproduksi",
    "total_qty_setelah_repair_reproduksi", "tested_by2", "assessment_by83",
    "dept_assessment94",
)

QC_AQPA_MANUAL_FIELDS = tuple(
    [field for field in QC_MANUAL_FIELDS if field != "qty_produksi"] + ["qty_pesanan"]
)


def _qc_aqpa_manual_table_sql():
    if DASHBOARD_DB_KIND == "postgres":
        return """
            CREATE TABLE IF NOT EXISTS qc_aqpa_report_manual (
                item_id TEXT PRIMARY KEY,
                manual_data TEXT NOT NULL DEFAULT '{}',
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by TEXT
            )
        """
    return """
        CREATE TABLE IF NOT EXISTS qc_aqpa_report_manual (
            item_id TEXT PRIMARY KEY,
            manual_data TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_by TEXT
        )
    """


def _apply_qc_formulas(manual, qty_barang=None):
    def number(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    qty_cek = number(manual.get("qty_cek"))
    hasil_ok = number(manual.get("hasil_ok"))
    hasil_ng = number(manual.get("hasil_ng"))
    manual["dept_assessment"] = str(manual.get("dept_assessment") or "").strip() or "QC"
    manual["ok_pct"] = (hasil_ok / qty_cek * 100) if qty_cek else 0
    manual["ng_pct"] = (hasil_ng / qty_cek * 100) if qty_cek else 0
    # Mengikuti formula workbook yang diberikan: Non Cek memakai Hasil NG.
    manual["non_cek_pct"] = (hasil_ng / qty_cek * 100) if qty_cek else 0
    if hasil_ok == qty_cek and hasil_ok != 0:
        manual["qc_status"] = "100% Good"
    elif hasil_ng == qty_cek and hasil_ng != 0:
        manual["qc_status"] = "NG 100%"
    else:
        manual["qc_status"] = "NG Partial"
    if qty_barang is not None:
        qty_order = number(qty_barang)
        qty_produksi = number(manual.get("qty_produksi"))
        if qty_order == qty_produksi or qty_order < qty_produksi:
            manual["qty_prod_vs_order_status"] = "Complete"
        elif qty_order > qty_produksi and qty_produksi > 0:
            manual["qty_prod_vs_order_status"] = "Selesai Sebagian"
        elif qty_produksi == 0:
            manual["qty_prod_vs_order_status"] = "Belum di produksi"
        else:
            manual["qty_prod_vs_order_status"] = ""
    qty_produksi = number(manual.get("qty_produksi"))
    if qty_produksi > qty_cek and qty_cek != 0 and qty_produksi != 0:
        manual["qty_prod_vs_check_status"] = "Sdh di Check Sebagian"
    elif qty_produksi == qty_cek and qty_produksi != 0:
        manual["qty_prod_vs_check_status"] = "All Checked"
    else:
        manual["qty_prod_vs_check_status"] = "Blm ada product"
    hasil_ng_is_filled = manual.get("hasil_ng") is not None and str(manual.get("hasil_ng")).strip() != ""
    dept_assessment = str(manual.get("dept_assessment") or "").strip().upper()
    manual["ng_assessment_pct"] = 100 if hasil_ng_is_filled and dept_assessment != "QC" else 0
    return manual


def _ensure_qc_report_manual_table():
    con = connect_dashboard_db()
    cur = con.cursor()
    if DASHBOARD_DB_KIND == "postgres":
        cur.execute("""
            CREATE TABLE IF NOT EXISTS qc_report_manual (
                wodet_id BIGINT PRIMARY KEY,
                manual_data TEXT NOT NULL DEFAULT '{}',
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by TEXT
            )
        """)
    else:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS qc_report_manual (
                wodet_id INTEGER PRIMARY KEY,
                manual_data TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by TEXT
            )
        """)
    con.commit()
    con.close()


@app.route("/api/qc/inspeksi-aqpa")
@jwt_required()
def api_qc_inspeksi_aqpa():
    if not (check_permission("qc") or check_permission("spk_monitoring")):
        return jsonify({"message": "Akses ditolak"}), 403

    api_key = os.getenv("AQPA_API_KEY", "").strip()
    if not api_key:
        return jsonify({
            "data": [], "total": 0, "portal_connected": False,
            "portal_message": "AQPA_API_KEY belum diatur pada backend GTE.",
        })

    try:
        offset = max(int(request.args.get("offset", 0)), 0)
        limit = max(1, min(int(request.args.get("limit", 20)), 100))
        params = {
            "offset": offset,
            "limit": limit,
            "include_payment": "0",
        }
        search = request.args.get("search", "").strip()
        date_from = request.args.get("date_from", "").strip()
        date_to = request.args.get("date_to", "").strip()
        if search:
            params["search"] = search
        if date_from:
            params["date_from"] = date_from
        if date_to:
            params["date_to"] = date_to

        base_url = os.getenv("AQPA_API_BASE_URL", "http://192.168.10.130:5000").strip()
        endpoint = f"{base_url.rstrip('/')}/api/integration/pembelian?{urlencode(params)}"
        req = UrlRequest(
            endpoint,
            headers={
                "X-API-Key": api_key,
                "Accept": "application/json",
                "User-Agent": "curl/8.0",
            },
            method="GET",
        )
        with urlopen(req, timeout=45) as response:
            payload = json.loads(response.read().decode("utf-8"))

        # AQPA is the source of the full purchase list. Enrich each purchase
        # item with a GTE SPK when its PO (and, where possible, item) matches.
        # Failure to read GTE SPKs must not hide otherwise valid AQPA purchases.
        spk_by_po = {}
        spk_by_po_item = {}
        aqpa_items = payload.get("data", []) if isinstance(payload, dict) else []
        po_numbers = sorted({
            str(item.get("no_pembelian") or "").strip().upper()
            for item in aqpa_items
            if str(item.get("no_pembelian") or "").strip()
        })
        if po_numbers:
            spk_con = None
            try:
                spk_con = fdb.connect(**DB_CONFIG)
                spk_cur = spk_con.cursor()
                spk_cur.execute(f"""
                    SELECT DISTINCT TRIM(so.PONO), TRIM(det.ITEMNO),
                           TRIM(w.WONO), w.WODATE
                    FROM WO w
                    JOIN WODET det ON det.WOID = w.ID
                    JOIN SO so ON so.SOID = det.SOID
                    WHERE UPPER(TRIM(COALESCE(so.PONO, ''))) IN ({_build_in_clause(po_numbers)})
                    ORDER BY TRIM(so.PONO), TRIM(w.WONO)
                """, po_numbers)
                for spk_po, spk_item, spk_no, spk_date in spk_cur.fetchall():
                    po_key = str(spk_po or "").strip().upper()
                    item_key = str(spk_item or "").strip().upper()
                    spk_entry = {
                        "no_spk": str(spk_no or "").strip(),
                        "tgl_spk": str(spk_date)[:10] if spk_date else "",
                    }
                    if not po_key or not spk_entry["no_spk"]:
                        continue
                    po_entries = spk_by_po.setdefault(po_key, [])
                    if spk_entry not in po_entries:
                        po_entries.append(spk_entry)
                    item_entries = spk_by_po_item.setdefault((po_key, item_key), [])
                    if item_key and spk_entry not in item_entries:
                        item_entries.append(spk_entry)
            except Exception:
                app.logger.exception("Gagal mencocokkan SPK GTE pada pembelian AQPA")
            finally:
                if spk_con is not None:
                    spk_con.close()

        records = []
        for index, item in enumerate(aqpa_items):
            po_no = str(item.get("no_pembelian") or "").strip()
            item_no = str(item.get("no_barang") or "").strip()
            item_no_normalized = item_no.upper()
            if (
                item_no_normalized == "0"
                or item_no_normalized.startswith("6.00")
                or item_no_normalized.startswith("1.00")
            ):
                continue
            vendor_no = str(item.get("no_pemasok") or "").strip()
            if vendor_no.upper().startswith("A"):
                vendor_no = f"V-{vendor_no[1:].lstrip('- ').strip()}"
            matching_spks = (
                spk_by_po_item.get((po_no.upper(), item_no.upper()))
                or spk_by_po.get(po_no.upper(), [])
            )
            identity = json.dumps([
                po_no, item.get("no_permintaan") or "", item.get("so_no") or "",
                item_no, item.get("qty") or 0, item.get("uom") or "", vendor_no,
                item.get("tgl_pembelian") or "", item.get("tgl_ekspetasi") or "",
                item.get("no_penerimaan_barang") or "",
            ], ensure_ascii=False, separators=(",", ":"))
            records.append({
                "id": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
                "no_po": po_no,
                "no_spk": ", ".join(entry["no_spk"] for entry in matching_spks),
                "tgl_spk": ", ".join(entry["tgl_spk"] for entry in matching_spks if entry["tgl_spk"]),
                "tgl_po": item.get("tgl_pembelian") or "",
                "tgl_ekspetasi": item.get("tgl_ekspetasi") or "",
                "no_pr": item.get("no_permintaan") or "",
                "tgl_pr": item.get("tgl_permintaan") or "",
                "tgl_target_pr": item.get("tgl_target_permintaan") or "",
                "vendor_no": vendor_no,
                "vendor": item.get("nama_pemasok") or "",
                "no_barang": item_no,
                "deskripsi_barang": item.get("deskripsi_barang") or "",
                "qty": item.get("qty") or 0,
                "uom": item.get("uom") or "",
                "harga": item.get("price") or 0,
                "nilai": item.get("amount") or 0,
                "no_so": item.get("so_no") or "",
                "no_penerimaan": item.get("no_penerimaan_barang") or "",
                "tgl_penerimaan": item.get("tgl_penerimaan_barang") or "",
            })
        _ensure_qc_aqpa_manual_table()
        if records:
            dashboard_con = connect_dashboard_db()
            dashboard_cur = dashboard_con.cursor()
            item_ids = [record["id"] for record in records]
            placeholders = ",".join("?" for _ in item_ids)
            dashboard_cur.execute(f"""
                SELECT item_id, manual_data
                FROM qc_aqpa_report_manual
                WHERE item_id IN ({placeholders})
            """, item_ids)
            manual_by_id = {}
            for item_id, manual_data in dashboard_cur.fetchall():
                try:
                    manual_by_id[str(item_id)] = json.loads(manual_data or "{}")
                except (TypeError, ValueError):
                    manual_by_id[str(item_id)] = {}
            dashboard_con.close()
            for record in records:
                record.update({
                    key: value for key, value in manual_by_id.get(record["id"], {}).items()
                    if key in QC_AQPA_MANUAL_FIELDS
                })
        meta = payload.get("meta", {}) if isinstance(payload, dict) else {}
        total = int(payload.get("total_rows", meta.get("total_rows", 0)) or 0)
        return jsonify({
            "data": records, "total": total,
            "source_count": len(aqpa_items), "source_total": total,
            "portal_connected": True, "portal_message": "",
        })
    except HTTPError as exc:
        if exc.code in (401, 403, 503):
            message_text = f"API AQPA menolak autentikasi (HTTP {exc.code}); periksa API key integrasi."
        else:
            message_text = f"API pembelian AQPA merespons HTTP {exc.code}."
        return jsonify({"data": [], "total": 0, "portal_connected": False, "portal_message": message_text})
    except (URLError, TimeoutError) as exc:
        app.logger.warning("Gagal menjangkau daftar pembelian AQPA: %s", type(exc).__name__)
        return jsonify({
            "data": [], "total": 0, "portal_connected": False,
            "portal_message": "Backend GTE tidak dapat menjangkau daftar pembelian AQPA.",
        })
    except Exception as exc:
        app.logger.exception("Gagal memuat daftar pembelian AQPA")
        return jsonify({
            "data": [], "total": 0, "portal_connected": False,
            "portal_message": "Gagal membaca daftar pembelian AQPA. Periksa log backend.",
        })


def _ensure_qc_aqpa_manual_table():
    con = connect_dashboard_db()
    cur = con.cursor()
    cur.execute(_qc_aqpa_manual_table_sql())
    con.commit()
    con.close()


@app.route("/api/qc/inspeksi-aqpa/manual", methods=["GET", "PUT"])
@jwt_required()
def api_qc_inspeksi_aqpa_manual():
    if not (check_permission("qc") or check_permission("spk_monitoring")):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        payload = request.get_json(silent=True) or {}
        item_id = str(request.args.get("item_id") or payload.get("item_id") or "").strip()
        if not item_id or len(item_id) > 128:
            return jsonify({"message": "Referensi item AQPA tidak valid"}), 400

        _ensure_qc_aqpa_manual_table()
        con = connect_dashboard_db()
        cur = con.cursor()
        cur.execute("SELECT manual_data FROM qc_aqpa_report_manual WHERE item_id = ?", (item_id,))
        row = cur.fetchone()
        try:
            manual = json.loads(row[0] or "{}") if row else {}
        except (TypeError, ValueError):
            manual = {}

        if request.method == "GET":
            con.close()
            return jsonify({"item_id": item_id, "data": manual})

        if not isinstance(payload, dict):
            con.close()
            return jsonify({"message": "Data inspeksi AQPA tidak valid"}), 400
        manual = {field: manual.get(field, "") for field in QC_AQPA_MANUAL_FIELDS}
        manual.update({
            field: payload[field]
            for field in QC_AQPA_MANUAL_FIELDS
            if field in payload
        })
        try:
            qty_cek = float(manual.get("qty_cek") or 0)
            hasil_ok = float(manual.get("hasil_ok") or 0)
            hasil_ng = float(manual.get("hasil_ng") or 0)
        except (TypeError, ValueError):
            con.close()
            return jsonify({"message": "Qty Cek, Hasil OK, dan Hasil NG harus berupa angka"}), 400
        if hasil_ok < 0 or hasil_ng < 0 or hasil_ok + hasil_ng > qty_cek:
            con.close()
            return jsonify({"message": "Hasil OK dan Hasil NG tidak boleh melebihi Qty Cek"}), 400

        manual["qty_pesanan"] = manual.get("qty_pesanan", "")
        manual["dept_assessment"] = str(manual.get("dept_assessment") or "").strip() or "QC"
        manual["ok_pct"] = hasil_ok / qty_cek * 100 if qty_cek else 0
        manual["ng_pct"] = hasil_ng / qty_cek * 100 if qty_cek else 0
        manual["non_cek_pct"] = hasil_ng / qty_cek * 100 if qty_cek else 0
        if hasil_ok == qty_cek and hasil_ok != 0:
            manual["qc_status"] = "100% Good"
        elif hasil_ng == qty_cek and hasil_ng != 0:
            manual["qc_status"] = "NG 100%"
        else:
            manual["qc_status"] = "NG Partial"
        manual["ng_assessment_pct"] = 100 if (
            manual.get("hasil_ng") not in (None, "")
            and str(manual.get("dept_assessment") or "").strip().upper() != "QC"
        ) else 0

        user = get_current_user()
        cur.execute("""
            INSERT INTO qc_aqpa_report_manual (item_id, manual_data, updated_at, updated_by)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(item_id) DO UPDATE SET
                manual_data = excluded.manual_data,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = excluded.updated_by
        """, (item_id, json.dumps(manual, ensure_ascii=False), user.get("username", "")))
        con.commit()
        con.close()
        log_activity(
            username=user.get("username", ""), action="update", module="qc",
            description="Update data Inspeksi AQPA", metadata={"item_id": item_id},
        )
        return jsonify({"message": "Data Inspeksi AQPA berhasil disimpan", "item_id": item_id})
    except Exception as exc:
        app.logger.exception("Gagal memuat atau menyimpan manual data Inspeksi AQPA")
        return jsonify({"message": "Gagal memproses data Inspeksi AQPA", "error": str(exc)}), 500


@app.route("/api/qc/summary")
@jwt_required()
def api_qc_summary():
    if not (check_permission("qc") or check_permission("spk_monitoring")):
        return jsonify({"message": "Akses ditolak"}), 403

    con = None
    dashboard_con = None
    try:
        search = request.args.get("search", "").strip()
        date_from = request.args.get("date_from", "").strip()
        date_to = request.args.get("date_to", "").strip()
        conditions = ["1=1"]
        params = []
        if date_from:
            conditions.append("w.WODATE >= ?")
            params.append(date_from)
        if date_to:
            conditions.append("w.WODATE <= ?")
            params.append(date_to)
        if search:
            conditions.append("""(
                LOWER(w.WONO) CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO) CONTAINING LOWER(?)
                OR LOWER(COALESCE(i.ITEMDESCRIPTION, det.JOBDESCRIPTION)) CONTAINING LOWER(?)
                OR LOWER(COALESCE(det.JOBDESCRIPTION, w.DESCRIPTION)) CONTAINING LOWER(?)
                OR LOWER(so.SONO) CONTAINING LOWER(?)
                OR LOWER(so.PONO) CONTAINING LOWER(?)
            )""")
            params.extend([search] * 6)

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        cur.execute(f"""
            SELECT det.ID, w.WONO, det.ITEMNO, det.QUANTITY
            FROM WO w
            JOIN WODET det ON det.WOID = w.ID
            LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
            LEFT JOIN SO so ON so.SOID = det.SOID
            WHERE {' AND '.join(conditions)}
        """, params)
        source_rows = cur.fetchall()
        con.close()
        con = None

        wodet_ids = [int(row[0] or 0) for row in source_rows if row[0]]
        manual_by_id = {}
        if wodet_ids:
            dashboard_con = connect_dashboard_db()
            dashboard_cur = dashboard_con.cursor()
            for start in range(0, len(wodet_ids), 500):
                id_batch = wodet_ids[start:start + 500]
                dashboard_cur.execute(f"""
                    SELECT wodet_id, manual_data
                    FROM qc_report_manual
                    WHERE wodet_id IN ({','.join('?' for _ in id_batch)})
                """, id_batch)
                for wodet_id, manual_data in dashboard_cur.fetchall():
                    try:
                        manual_by_id[int(wodet_id)] = json.loads(manual_data or "{}")
                    except (TypeError, ValueError):
                        manual_by_id[int(wodet_id)] = {}
            dashboard_con.close()
            dashboard_con = None

        def numeric(value):
            try:
                return float(value or 0)
            except (TypeError, ValueError):
                return 0.0

        totals = {
            "qty_cek": 0.0, "qty_ok": 0.0, "qty_ng": 0.0,
            "ng_visual": 0.0, "ng_dimensional": 0.0,
            "ng_material": 0.0, "ng_marking": 0.0,
            "qty_produksi": 0.0,
        }
        inspector_summary = {}
        checked_items = set()
        produced_items = set()
        checked_spks = set()
        produced_spks = set()
        for wodet_id, spk_no, item_no, _order_qty in source_rows:
            manual = manual_by_id.get(int(wodet_id or 0), {})
            qty_cek = numeric(manual.get("qty_cek"))
            qty_produksi = numeric(manual.get("qty_produksi"))
            totals["qty_cek"] += qty_cek
            totals["qty_ok"] += numeric(manual.get("hasil_ok"))
            totals["qty_ng"] += numeric(manual.get("hasil_ng"))
            totals["ng_visual"] += numeric(manual.get("ng_visual"))
            totals["ng_dimensional"] += numeric(manual.get("ng_dimensional"))
            totals["ng_material"] += numeric(manual.get("ng_material"))
            totals["ng_marking"] += numeric(manual.get("ng_marking"))
            totals["qty_produksi"] += qty_produksi
            inspector = str(manual.get("checked_by") or "").strip() or "Belum ditentukan"
            inspector_data = inspector_summary.setdefault(inspector, {
                "inspector": inspector, "spks": set(), "items": set(), "qty_cek": 0.0,
            })
            if qty_cek > 0:
                inspector_data["spks"].add(str(spk_no or "").strip().upper())
                inspector_data["items"].add((str(spk_no or "").strip().upper(), str(item_no or "").strip().upper()))
            inspector_data["qty_cek"] += qty_cek
            item_key = (str(spk_no or "").strip().upper(), str(item_no or "").strip().upper())
            spk_key = item_key[0]
            if qty_cek > 0:
                checked_items.add(item_key)
                checked_spks.add(spk_key)
            if qty_produksi > 0:
                produced_items.add(item_key)
                produced_spks.add(spk_key)

        def ratio(numerator, denominator):
            return round(numerator / denominator * 100, 2) if denominator else 0

        return jsonify({
            "totals": totals,
            "ng_ratio_pct": ratio(totals["qty_ng"], totals["qty_cek"]),
            "ng_category_pct": {
                "visual": ratio(totals["ng_visual"], totals["qty_ng"]),
                "dimensional": ratio(totals["ng_dimensional"], totals["qty_ng"]),
                "material": ratio(totals["ng_material"], totals["qty_ng"]),
                "marking": ratio(totals["ng_marking"], totals["qty_ng"]),
            },
            "items": {
                "checked": len(checked_items), "produced": len(produced_items),
                "checked_pct": ratio(len(checked_items), len(produced_items)),
            },
            "quantities": {
                "checked": totals["qty_cek"], "produced": totals["qty_produksi"],
                "checked_pct": ratio(totals["qty_cek"], totals["qty_produksi"]),
            },
            "spks": {
                "checked": len(checked_spks), "produced": len(produced_spks),
                "checked_pct": ratio(len(checked_spks), len(produced_spks)),
            },
            "inspectors": [
                {
                    "inspector": item["inspector"],
                    "spk_cek": len(item["spks"]),
                    "item_cek": len(item["items"]),
                    "qty_cek": item["qty_cek"],
                }
                for item in sorted(inspector_summary.values(), key=lambda value: value["inspector"].casefold())
            ],
            "row_count": len(source_rows),
        })
    except Exception as exc:
        if con is not None:
            con.close()
        if dashboard_con is not None:
            dashboard_con.close()
        app.logger.exception("Gagal membuat ringkasan QC")
        return jsonify({"message": "Gagal membuat ringkasan Inspeksi SPK", "error": str(exc)}), 500


@app.route("/api/qc")
@jwt_required()
def api_qc_report():
    if not (check_permission("qc") or check_permission("spk_monitoring")):
        return jsonify({"message": "Akses ditolak"}), 403
    con = None
    try:
        search = request.args.get("search", "").strip()
        date_from = request.args.get("date_from", "").strip()
        date_to = request.args.get("date_to", "").strip()
        offset = max(int(request.args.get("offset", 0)), 0)
        limit = max(1, min(int(request.args.get("limit", 20)), 100))
        conditions = ["1=1"]
        params = []
        if date_from:
            conditions.append("w.WODATE >= ?")
            params.append(date_from)
        if date_to:
            conditions.append("w.WODATE <= ?")
            params.append(date_to)
        if search:
            conditions.append("""(
                LOWER(w.WONO) CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO) CONTAINING LOWER(?)
                OR LOWER(COALESCE(i.ITEMDESCRIPTION, det.JOBDESCRIPTION)) CONTAINING LOWER(?)
                OR LOWER(COALESCE(det.JOBDESCRIPTION, w.DESCRIPTION)) CONTAINING LOWER(?)
                OR LOWER(so.SONO) CONTAINING LOWER(?)
                OR LOWER(so.PONO) CONTAINING LOWER(?)
            )""")
            params.extend([search] * 6)
        if str(request.args.get("aqpa_only", "")).strip().lower() in ("1", "true", "yes"):
            conditions.append("UPPER(TRIM(COALESCE(so.PONO, ''))) STARTING WITH 'AI-S'")
        where_sql = " AND ".join(conditions)

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        item_columns = _get_table_columns(cur, "ITEM")
        category_product_col = _siinas_pick_column(
            item_columns, ("CATEGORYPRODUCT", "ITEMRESERVED2", "RESERVED2")
        )
        category_product_expr = (
            f"CAST(i.{_identifier(category_product_col)} AS VARCHAR(255))"
            if category_product_col else "CAST('' AS VARCHAR(255))"
        )
        cur.execute(f"""
            SELECT COUNT(*)
            FROM WO w
            JOIN WODET det ON det.WOID = w.ID
            LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
            LEFT JOIN SO so ON so.SOID = det.SOID
            WHERE {where_sql}
        """, params)
        total = int(cur.fetchone()[0] or 0)
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                det.ID,
                w.WONO,
                w.WODATE,
                w.EXPECTEDDATE,
                so.PONO,
                so.SONO,
                so.SODATE,
                det.ITEMNO,
                COALESCE(i.ITEMDESCRIPTION, det.JOBDESCRIPTION),
                {category_product_expr},
                COALESCE(NULLIF(TRIM(det.JOBDESCRIPTION), ''), w.DESCRIPTION),
                det.QUANTITY,
                det.UNIT,
                det.STATUS
            FROM WO w
            JOIN WODET det ON det.WOID = w.ID
            LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
            LEFT JOIN SO so ON so.SOID = det.SOID
            WHERE {where_sql}
            ORDER BY w.WODATE DESC, w.WONO, det.NOJOB, det.ID
        """, [limit, offset] + params)
        spk_rows = cur.fetchall()
        wodet_ids = [int(row[0] or 0) for row in spk_rows if row[0]]
        material_lines_by_wodet = {}
        direct_issue_by_wodet = {}
        production_by_wodet = set()
        if wodet_ids:
            placeholders = _build_in_clause(wodet_ids)
            cur.execute(f"""
                SELECT wdm.WODETID, wdm.QUANTITY, wdm.QTYTAKEN,
                       (SELECT SUM(md.QUANTITY)
                        FROM MATRLSDET md
                        WHERE md.WODETID = wdm.ID)
                FROM WODETMAT wdm
                WHERE wdm.WODETID IN ({placeholders})
            """, wodet_ids)
            for target_id, planned_qty, qty_taken, qty_issued in cur.fetchall():
                material_lines_by_wodet.setdefault(int(target_id or 0), []).append((
                    float(planned_qty or 0),
                    max(float(qty_taken or 0), float(qty_issued or 0)),
                ))

            cur.execute(f"""
                SELECT md.WODETID, SUM(md.QUANTITY)
                FROM MATRLSDET md
                WHERE md.WODETID IN ({placeholders})
                GROUP BY md.WODETID
            """, wodet_ids)
            direct_issue_by_wodet = {
                int(target_id or 0): float(qty or 0)
                for target_id, qty in cur.fetchall()
            }

            cur.execute(f"""
                SELECT prd.WODETID
                FROM PRODRESULTDET prd
                WHERE prd.WODETID IN ({placeholders})
                GROUP BY prd.WODETID
            """, wodet_ids)
            production_by_wodet = {int(row[0] or 0) for row in cur.fetchall()}
        con.close()
        con = None

        _ensure_qc_report_manual_table()
        wodet_ids = [int(row[0] or 0) for row in spk_rows if row[0]]
        manual_by_id = {}
        if wodet_ids:
            dashboard_con = connect_dashboard_db()
            dashboard_cur = dashboard_con.cursor()
            placeholders = ",".join("?" for _ in wodet_ids)
            dashboard_cur.execute(f"""
                SELECT wodet_id, manual_data
                FROM qc_report_manual
                WHERE wodet_id IN ({placeholders})
            """, wodet_ids)
            for wodet_id, manual_data in dashboard_cur.fetchall():
                try:
                    parsed = json.loads(manual_data or "{}")
                except (TypeError, ValueError):
                    parsed = {}
                manual_by_id[int(wodet_id)] = {
                    key: parsed.get(key, "") for key in QC_MANUAL_FIELDS
                }
            dashboard_con.close()

        data = []
        for row in spk_rows:
            wodet_id = int(row[0] or 0)
            record = {
                "wodet_id": wodet_id,
                "no_spk": str(row[1] or "").strip(),
                "tanggal_spk": str(row[2])[:10] if row[2] else "",
                "tgl_diharapkan": str(row[3])[:10] if row[3] else "",
                "no_po": str(row[4] or "").strip(),
                "no_so": str(row[5] or "").strip(),
                "tgl_so": str(row[6])[:10] if row[6] else "",
                "no_barang": str(row[7] or "").strip(),
                "deskripsi_barang": str(row[8] or "").strip(),
                "category_product": str(row[9] or "").strip(),
                "keterangan": str(row[10] or "").strip(),
                "qty_barang": float(row[11] or 0),
                "uom": str(row[12] or "").strip(),
                "status_spk": "Belum dimulai",
            }
            material_lines = material_lines_by_wodet.get(wodet_id, [])
            has_material_issue = (
                any(qty_issued > 0.0001 for _planned, qty_issued in material_lines)
                or direct_issue_by_wodet.get(wodet_id, 0) > 0.0001
            )
            materials_fully_issued = bool(material_lines) and all(
                planned_qty > 0 and qty_issued + 0.0001 >= planned_qty
                for planned_qty, qty_issued in material_lines
            )
            if materials_fully_issued or wodet_id in production_by_wodet:
                record["status_spk"] = "Selesai"
            elif has_material_issue:
                record["status_spk"] = "Diproses"
            record.update(_apply_qc_formulas(
                manual_by_id.get(wodet_id, {key: "" for key in QC_MANUAL_FIELDS}),
                qty_barang=record["qty_barang"],
            ))
            data.append(record)
        return jsonify({"data": data, "total": total})
    except Exception as exc:
        if con is not None:
            con.close()
        app.logger.exception("Gagal memuat report QC")
        return jsonify({"message": "Gagal memuat report QC", "error": str(exc)}), 500


@app.route("/api/qc/<int:wodet_id>", methods=["PUT"])
@jwt_required()
def api_qc_report_update(wodet_id):
    if not (check_permission("qc") or check_permission("spk_monitoring")):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"message": "Data inspeksi tidak valid"}), 400
        source_con = fdb.connect(**DB_CONFIG)
        source_cur = source_con.cursor()
        source_cur.execute("SELECT FIRST 1 ID, QUANTITY FROM WODET WHERE ID = ?", (wodet_id,))
        exists = source_cur.fetchone()
        source_con.close()
        if not exists:
            return jsonify({"message": "Baris SPK tidak ditemukan"}), 404

        # Support both the full inspection form and the separate concession form:
        # each save only patches fields it sends, preserving the other form's data.
        _ensure_qc_report_manual_table()
        dashboard_con = connect_dashboard_db()
        dashboard_cur = dashboard_con.cursor()
        dashboard_cur.execute(
            "SELECT manual_data FROM qc_report_manual WHERE wodet_id = ?",
            (wodet_id,),
        )
        previous_row = dashboard_cur.fetchone()
        dashboard_con.close()
        try:
            manual = json.loads(previous_row[0] or "{}") if previous_row else {}
        except (TypeError, ValueError):
            manual = {}
        manual = {field: manual.get(field, "") for field in QC_MANUAL_FIELDS}
        manual.update({field: payload[field] for field in QC_MANUAL_FIELDS if field in payload})
        try:
            qty_cek = float(manual.get("qty_cek") or 0)
            hasil_ok = float(manual.get("hasil_ok") or 0)
            hasil_ng = float(manual.get("hasil_ng") or 0)
        except (TypeError, ValueError):
            return jsonify({"message": "Qty Cek, Hasil OK, dan Hasil NG harus berupa angka"}), 400
        if hasil_ok < 0 or hasil_ng < 0:
            return jsonify({"message": "Hasil OK dan Hasil NG tidak boleh kurang dari 0"}), 400
        if hasil_ok + hasil_ng > qty_cek:
            return jsonify({"message": "Jumlah Hasil OK dan Hasil NG tidak boleh melebihi Qty Cek"}), 400
        manual = _apply_qc_formulas(manual, qty_barang=exists[1])

        user = get_current_user()
        con = connect_dashboard_db()
        cur = con.cursor()
        cur.execute("""
            INSERT INTO qc_report_manual (wodet_id, manual_data, updated_at, updated_by)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(wodet_id) DO UPDATE SET
                manual_data = excluded.manual_data,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = excluded.updated_by
        """, (wodet_id, json.dumps(manual, ensure_ascii=False), user.get("username", "")))
        con.commit()
        con.close()
        return jsonify({"message": "Data QC berhasil disimpan", "wodet_id": wodet_id})
    except Exception as exc:
        app.logger.exception("Gagal menyimpan data QC untuk WODET %s", wodet_id)
        return jsonify({"message": "Gagal menyimpan data QC", "error": str(exc)}), 500


@app.route("/api/spk")
@jwt_required()
def api_spk():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        status    = request.args.get("status", "")
        offset    = int(request.args.get("offset", 0))
        limit     = int(request.args.get("limit", 50))
        skip_count = request.args.get("skip_count", "").lower() in ("1", "true", "yes")
        query_limit = limit + 1 if skip_count else limit
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions   = ["1=1"]
        params_where = []

        if "SPK-" in search.upper():
            conditions.append("w.WONO CONTAINING ?")
            params_where.append(search)
        elif search:
            conditions.append("""(
                LOWER(w.WONO)               CONTAINING LOWER(?)
                OR LOWER(w.DESCRIPTION)     CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO)        CONTAINING LOWER(?)
                OR LOWER(det.JOBDESCRIPTION) CONTAINING LOWER(?)
                OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
                OR LOWER(so.SONO)           CONTAINING LOWER(?)
                OR LOWER(so.PONO)           CONTAINING LOWER(?)
            )""")
            params_where += [search] * 7

        status_condition = _spk_item_status_condition(status)
        if status_condition:
            conditions.append(status_condition)

        product = request.args.get("product", "").strip()
        if product:
            conditions.append(f"{_monitoring_formula_product_expr(cur)} = ?")
            params_where.append(product)

        where_sql = " AND ".join(conditions)

        total_spk = total_rows = spk_selesai = spk_berjalan = item_selesai_gp = None
        if not skip_count:
            # Count distinct SPK untuk summary
            cur.execute(f"""
            SELECT COUNT(DISTINCT w.ID)
            FROM WO w
            LEFT JOIN WODET det ON det.WOID  = w.ID
            LEFT JOIN SO so     ON so.SOID   = det.SOID
            LEFT JOIN ITEM i    ON i.ITEMNO  = det.ITEMNO
            WHERE {where_sql}
            """, params_where)
            total_spk = int(cur.fetchone()[0] or 0)

        # Count total rows
            cur.execute(f"""
            SELECT COUNT(*)
            FROM WO w
            LEFT JOIN WODET det ON det.WOID  = w.ID
            LEFT JOIN SO so     ON so.SOID   = det.SOID
            LEFT JOIN ITEM i    ON i.ITEMNO  = det.ITEMNO
            WHERE {where_sql}
            """, params_where)
            total_rows = int(cur.fetchone()[0] or 0)

            cur.execute(f"""
            SELECT
                SUM(CASE WHEN spk_status = 2 THEN 1 ELSE 0 END),
                SUM(CASE WHEN spk_status <> 2 THEN 1 ELSE 0 END)
            FROM (
                SELECT
                    w.ID,
                    MIN(COALESCE(det.STATUS, 0)) AS spk_status
                FROM WO w
                LEFT JOIN WODET det ON det.WOID  = w.ID
                LEFT JOIN SO so     ON so.SOID   = det.SOID
                LEFT JOIN ITEM i    ON i.ITEMNO  = det.ITEMNO
                WHERE {where_sql}
                GROUP BY w.ID
            ) x
            """, params_where)
            status_row = cur.fetchone()
            spk_selesai = int(status_row[0] or 0)
            spk_berjalan = int(status_row[1] or 0)

            cur.execute(f"""
            SELECT COUNT(*)
            FROM WO w
            LEFT JOIN WODET det ON det.WOID  = w.ID
            LEFT JOIN SO so     ON so.SOID   = det.SOID
            LEFT JOIN ITEM i    ON i.ITEMNO  = det.ITEMNO
            WHERE {where_sql}
              AND EXISTS (
                  SELECT 1
                  FROM PRODRESULTDET prd
                  JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
                  WHERE prd.WODETID = det.ID
              )
            """, params_where)
            item_selesai_gp = int(cur.fetchone()[0] or 0)

        # Query utama
        # Tgl Selesai: PRODRESULTDET.WODETID = WODET.ID
        #              → PRODRESULT.ID = PRODRESULTDET.PRODRESULTID
        #              → MAX(PRODRESULT.RESULTDATE)
        cur.execute(f"""
            WITH
            page_rows AS (
                SELECT FIRST ? SKIP ?
                    det.ID AS WODET_ID,
                    w.WONO,
                    w.WODATE,
                    w.EXPECTEDDATE,
                    w.DESCRIPTION,
                    det.ITEMNO,
                    det.JOBDESCRIPTION,
                    det.QUANTITY,
                    det.UNIT,
                    det.STATUS,
                    i.ITEMDESCRIPTION,
                    i.TIPEPERSEDIAAN,
                    so.SONO,
                    so.PONO,
                    det.NOJOB,
                    det.ITEMRESERVED1,
                    det.ITEMRESERVED3,
                    det.SOID AS SO_ID
                FROM WO w
                LEFT JOIN WODET det ON det.WOID  = w.ID
                LEFT JOIN SO so     ON so.SOID   = det.SOID
                LEFT JOIN ITEM i    ON i.ITEMNO  = det.ITEMNO
                WHERE {where_sql}
                ORDER BY w.WODATE DESC, w.WONO, det.NOJOB
            )
            SELECT
                p.WODET_ID,
                p.WONO,
                p.WODATE,
                p.EXPECTEDDATE,
                p.DESCRIPTION,
                p.ITEMNO,
                p.JOBDESCRIPTION,
                p.QUANTITY,
                p.UNIT,
                p.STATUS,
                p.ITEMDESCRIPTION,
                p.TIPEPERSEDIAAN,
                p.SONO,
                p.PONO,
                p.ITEMRESERVED1,
                p.ITEMRESERVED3,
                (SELECT MAX(pr.RESULTDATE)
                 FROM PRODRESULTDET prd
                 JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
                 WHERE prd.WODETID = p.WODET_ID),
                (SELECT SUM(COALESCE(prd.QUANTITY, 0))
                 FROM PRODRESULTDET prd
                 WHERE prd.WODETID = p.WODET_ID),
                (SELECT SUM(wdm.QUANTITY)
                 FROM WODETMAT wdm
                 WHERE wdm.WODETID = p.WODET_ID),
                (SELECT SUM(COALESCE(wdm.QTYTAKEN, 0))
                 FROM WODETMAT wdm
                 WHERE wdm.WODETID = p.WODET_ID),
                COALESCE(
                    (SELECT SUM(md.QUANTITY)
                     FROM WODETMAT wdm
                     JOIN MATRLSDET md ON md.WODETID = wdm.ID
                     WHERE wdm.WODETID = p.WODET_ID),
                     (SELECT SUM(md.QUANTITY)
                      FROM MATRLSDET md
                      WHERE md.WODETID = p.WODET_ID),
                     0
                 ),
                 (SELECT FIRST 1
                     sd.QUANTITY * sd.UNITPRICE
                     * (1 - COALESCE(CAST(NULLIF(TRIM(sd.DISCPC), '') AS DOUBLE PRECISION), 0) / 100)
                  FROM SODET sd
                  WHERE sd.SOID = p.SO_ID AND sd.ITEMNO = p.ITEMNO
                  ORDER BY sd.SEQ)
            FROM page_rows p
            ORDER BY p.WODATE DESC, p.WONO, p.NOJOB
        """, [query_limit, offset] + params_where)

        rows = cur.fetchall()
        has_more = skip_count and len(rows) > limit
        if has_more:
            rows = rows[:limit]

        visible_wodet_ids = sorted({int(row[0] or 0) for row in rows if row[0]})
        if visible_wodet_ids:
            cur.execute(f"""
                SELECT w.WODETID, w.ITEMNO, SUM(w.QUANTITY), MAX(w.UNIT)
                FROM WODETMAT w
                WHERE w.WODETID IN ({_build_in_clause(visible_wodet_ids)})
                GROUP BY w.WODETID, w.ITEMNO
            """, visible_wodet_ids)
            polling_material_maps = {}
            for material_row in cur.fetchall():
                target_id = int(material_row[0] or 0)
                material_no = str(material_row[1] or "").strip()
                if not target_id or not material_no:
                    continue
                polling_material_maps.setdefault(target_id, {"spk_map": {}})["spk_map"][material_no] = {
                    "qty": float(material_row[2] or 0),
                    "unit": str(material_row[3] or "").strip(),
                }
            try:
                _record_spk_material_qty_snapshots(polling_material_maps, include_history=False)
            except Exception as snapshot_error:
                app.logger.exception("Gagal polling riwayat Qty material SPK: %s", snapshot_error)
        con.close()

        data = []
        for r in rows:
            qty_spk = float(r[7] or 0)
            total_qty_hasil = float(r[17] or 0)
            total_mat_plan = float(r[18] or 0)
            total_qtytaken = float(r[19] or 0)
            total_keluar   = float(r[20] or 0)
            total_processed = max(total_qtytaken, total_keluar)
            material_progress = round(min((total_processed / total_mat_plan) * 100, 100.0), 1) if total_mat_plan > 0 else 0.0
            is_production_done = qty_spk <= 0 or total_qty_hasil + 0.0001 >= qty_spk
            tgl_selesai = str(r[16]) if r[16] and is_production_done else ""

            if is_production_done and total_qty_hasil > 0:
                production_status = "Selesai"
            elif total_qty_hasil > 0 or material_progress > 0:
                production_status = "In Progress"
            else:
                production_status = "Belum Mulai"

            data.append({
                "wodet_id":           int(r[0] or 0),
                "no_spk":             str(r[1]  or "").strip(),
                "tanggal":            str(r[2])  if r[2] else "",
                "estimasi":           str(r[3])  if r[3] else "",
                "deskripsi":          str(r[4]  or "").strip(),
                "no_barang":          str(r[5]  or "").strip(),
                "job_desc":           str(r[6]  or "").strip(),
                "qty":                qty_spk,
                "uom":                str(r[8]  or "").strip(),
                "status_barang":      int(r[9]  or 0),
                "nama_barang":        str(r[10] or "").strip(),
                "tipe_persediaan":    str(r[11] or "").strip(),
                "no_pesanan":         str(r[12] or "").strip(),   # SO.SONO — kosong jika SPK internal
                "no_po":              str(r[13] or "").strip(),   # SO.PONO — No PO dari customer
                "keterangan":         str(r[14] or "").strip(),
                "qty_konversi":       str(r[15] or "").strip(),
                "tgl_selesai":        tgl_selesai,                # Terisi hanya jika total hasil produksi sudah memenuhi qty SPK
                "qty_hasil_produksi": total_qty_hasil,
                "total_mat_plan":     total_mat_plan,
                 "total_mat_keluar":   total_processed,
                 "material_progress":  material_progress,
                 "production_status":  production_status,
                 "sales_total":        float(r[21]) if r[21] is not None else None,
             })

        return jsonify({
            "data":       filter_record_columns("spk", data),
            "total":      total_rows,
            "total_spk":  total_spk,
            "total_item": total_rows,
            "spk_selesai": spk_selesai,
            "spk_berjalan": spk_berjalan,
            "item_selesai_gp": item_selesai_gp,
            "has_more": has_more,
        })

    except Exception as e:
        print(f"Error api_spk: {e}")
        return jsonify({"data": [], "total": 0, "total_spk": 0, "total_item": 0, "error": str(e)})

# ─── DAFTAR SPM (Surat Pengeluaran Material) ─────────────────────────────────
# Tambahkan endpoint ini ke server.py sebelum background_sync()
#
# Tabel:
#   MATRLS     → header SPM (No Pengeluaran, Tgl, Deskripsi)
#   MATRLSDET  → detail item (No Barang, Qty Keluar, Satuan)
#   WO         → Work Order (No Perintah Kerja, Tgl PK)
#   WODETMAT   → qty yang direncanakan + qty yang sudah diambil (untuk % )
#   ITEM       → deskripsi barang
#
# Persentase = (QTYTAKEN / QUANTITY) * 100 dari WODETMAT
# Jika QTYTAKEN NULL → hitung dari total qty keluar di MATRLSDET vs QUANTITY plan

def _spk_item_status_condition(status):
    has_gp = """
        EXISTS (
            SELECT 1
            FROM PRODRESULTDET prd
            JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
            WHERE prd.WODETID = det.ID
        )
    """
    has_material_progress = """
        (
            EXISTS (
                SELECT 1
                FROM WODETMAT wdm
                WHERE wdm.WODETID = det.ID
                  AND COALESCE(wdm.QTYTAKEN, 0) > 0
            )
            OR EXISTS (
                SELECT 1
                FROM MATRLSDET md
                JOIN WODETMAT wdm2 ON wdm2.ID = md.WODETID
                WHERE wdm2.WODETID = det.ID
                  AND COALESCE(md.QUANTITY, 0) > 0
            )
            OR EXISTS (
                SELECT 1
                FROM MATRLSDET md
                WHERE md.WODETID = det.ID
                  AND COALESCE(md.QUANTITY, 0) > 0
            )
        )
    """
    if status == "Selesai":
        return has_gp
    if status == "In Progress":
        return f"NOT {has_gp} AND {has_material_progress}"
    if status == "Belum Mulai":
        return f"NOT {has_gp} AND NOT {has_material_progress}"
    return None

@app.route("/api/spk/export")
@jwt_required()
def api_spk_export():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions = ["1=1"]
        params_where = []
        if search:
            conditions.append("""(
                LOWER(w.WONO)               CONTAINING LOWER(?)
                OR LOWER(w.DESCRIPTION)     CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO)        CONTAINING LOWER(?)
                OR LOWER(det.JOBDESCRIPTION) CONTAINING LOWER(?)
                OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
                OR LOWER(so.SONO)           CONTAINING LOWER(?)
                OR LOWER(so.PONO)           CONTAINING LOWER(?)
            )""")
            params_where += [search] * 7
        if date_from:
            conditions.append("w.WODATE >= ?")
            params_where.append(date_from)
        if date_to:
            conditions.append("w.WODATE <= ?")
            params_where.append(date_to)
        status_condition = _spk_item_status_condition(status)
        if status_condition:
            conditions.append(status_condition)

        product = request.args.get("product", "").strip()
        if product:
            conditions.append(f"{_monitoring_formula_product_expr(cur)} = ?")
            params_where.append(product)

        where_sql = " AND ".join(conditions)
        cur.execute(f"""
            WITH
            page_rows AS (
                SELECT
                    det.ID AS WODET_ID,
                    w.WONO,
                    w.WODATE,
                    w.EXPECTEDDATE,
                    w.DESCRIPTION,
                    det.ITEMNO,
                    det.JOBDESCRIPTION,
                    det.QUANTITY,
                    det.UNIT,
                    det.STATUS,
                    i.ITEMDESCRIPTION,
                    i.TIPEPERSEDIAAN,
                    so.SONO,
                    so.PONO,
                    det.NOJOB
                FROM WO w
                LEFT JOIN WODET det ON det.WOID = w.ID
                LEFT JOIN SO so ON so.SOID = det.SOID
                LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
                WHERE {where_sql}
            ),
            result_agg AS (
                SELECT
                    prd.WODETID,
                    MAX(pr.RESULTDATE) AS TGL_SELESAI,
                    SUM(COALESCE(prd.QUANTITY, 0)) AS TOTAL_QTY_HASIL
                FROM PRODRESULTDET prd
                JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
                JOIN page_rows p ON p.WODET_ID = prd.WODETID
                GROUP BY prd.WODETID
            ),
            mat_agg AS (
                SELECT
                    wdm.WODETID,
                    SUM(wdm.QUANTITY) AS TOTAL_MAT_PLAN,
                    SUM(COALESCE(wdm.QTYTAKEN, 0)) AS TOTAL_QTYTAKEN
                FROM WODETMAT wdm
                JOIN page_rows p ON p.WODET_ID = wdm.WODETID
                GROUP BY wdm.WODETID
            ),
            release_by_material AS (
                SELECT
                    wdm.WODETID,
                    SUM(md.QUANTITY) AS TOTAL_MAT_KELUAR
                FROM WODETMAT wdm
                JOIN page_rows p ON p.WODET_ID = wdm.WODETID
                JOIN MATRLSDET md ON md.WODETID = wdm.ID
                GROUP BY wdm.WODETID
            ),
            release_by_wodet AS (
                SELECT
                    md.WODETID,
                    SUM(md.QUANTITY) AS TOTAL_MAT_KELUAR
                FROM MATRLSDET md
                JOIN page_rows p ON p.WODET_ID = md.WODETID
                GROUP BY md.WODETID
            )
            SELECT
                p.WODET_ID,
                p.WONO,
                p.WODATE,
                p.EXPECTEDDATE,
                p.DESCRIPTION,
                p.ITEMNO,
                p.JOBDESCRIPTION,
                p.QUANTITY,
                p.UNIT,
                p.STATUS,
                p.ITEMDESCRIPTION,
                p.TIPEPERSEDIAAN,
                p.SONO,
                p.PONO,
                ra.TGL_SELESAI,
                ra.TOTAL_QTY_HASIL,
                ma.TOTAL_MAT_PLAN,
                ma.TOTAL_QTYTAKEN,
                COALESCE(rbm.TOTAL_MAT_KELUAR, rbw.TOTAL_MAT_KELUAR, 0) AS TOTAL_MAT_KELUAR
            FROM page_rows p
            LEFT JOIN result_agg ra ON ra.WODETID = p.WODET_ID
            LEFT JOIN mat_agg ma ON ma.WODETID = p.WODET_ID
            LEFT JOIN release_by_material rbm ON rbm.WODETID = p.WODET_ID
            LEFT JOIN release_by_wodet rbw ON rbw.WODETID = p.WODET_ID
            ORDER BY p.WODATE DESC, p.WONO, p.NOJOB
        """, params_where)

        rows = cur.fetchall()
        con.close()

        data = []
        for r in rows:
            qty_spk = float(r[7] or 0)
            total_qty_hasil = float(r[15] or 0)
            total_mat_plan = float(r[16] or 0)
            total_qtytaken = float(r[17] or 0)
            total_keluar = float(r[18] or 0)
            total_processed = max(total_qtytaken, total_keluar)
            material_progress = round(min((total_processed / total_mat_plan) * 100, 100.0), 1) if total_mat_plan > 0 else 0.0
            is_production_done = qty_spk <= 0 or total_qty_hasil + 0.0001 >= qty_spk
            if is_production_done and total_qty_hasil > 0:
                production_status = "Selesai"
            elif total_qty_hasil > 0 or material_progress > 0:
                production_status = "In Progress"
            else:
                production_status = "Belum Mulai"
            data.append({
                "wodet_id": int(r[0] or 0),
                "no_spk": str(r[1] or "").strip(),
                "tanggal": str(r[2]) if r[2] else "",
                "estimasi": str(r[3]) if r[3] else "",
                "deskripsi": str(r[4] or "").strip(),
                "no_barang": str(r[5] or "").strip(),
                "job_desc": str(r[6] or "").strip(),
                "qty": qty_spk,
                "uom": str(r[8] or "").strip(),
                "status_barang": int(r[9] or 0),
                "nama_barang": str(r[10] or "").strip(),
                "tipe_persediaan": str(r[11] or "").strip(),
                "no_pesanan": str(r[12] or "").strip(),
                "no_po": str(r[13] or "").strip(),
                "tgl_selesai": str(r[14]) if r[14] and is_production_done else "",
                "qty_hasil_produksi": total_qty_hasil,
                "total_mat_plan": total_mat_plan,
                "total_mat_keluar": total_processed,
                "material_progress": material_progress,
                "production_status": production_status,
            })

        data = filter_record_columns("spk", data)
        return jsonify({"data": data, "total_rows": len(data)})

    except Exception as e:
        print(f"Error api_spk_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/spm")
@jwt_required()
def api_spm():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")
        offset    = int(request.args.get("offset", 0))
        limit     = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions   = ["det.ITEMNO IS NOT NULL"]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(m.RELEASENO)     CONTAINING LOWER(?)
                OR LOWER(wo.WONO)      CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO)   CONTAINING LOWER(?)
                OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
                OR LOWER(m.DESCRIPTION) CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search]

        if date_from:
            conditions.append("m.RELEASEDATE >= ?")
            params_where.append(date_from)

        if date_to:
            conditions.append("m.RELEASEDATE <= ?")
            params_where.append(date_to)

        pct_expr = """
            CASE
                WHEN COALESCE(wdm.QUANTITY, 0) > 0 THEN
                    CASE
                        WHEN wdm.QTYTAKEN IS NOT NULL THEN COALESCE(wdm.QTYTAKEN, 0) / wdm.QUANTITY
                        ELSE COALESCE(det.QUANTITY, 0) / wdm.QUANTITY
                    END
                ELSE 0
            END
        """
        if status == "selesai":
            conditions.append(f"({pct_expr}) >= 1")
        elif status == "sebagian":
            conditions.append(f"({pct_expr}) > 0 AND ({pct_expr}) < 1")
        elif status == "belum":
            conditions.append(f"({pct_expr}) <= 0")

        where_sql = " AND ".join(conditions)

        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                m.RELEASENO,
                m.RELEASEDATE,
                wo.WONO,
                wo.WODATE,
                m.DESCRIPTION,
                det.ITEMNO,
                i.ITEMDESCRIPTION,
                det.UNIT,
                det.QUANTITY        AS QTY_KELUAR,
                wdm.QUANTITY        AS QTY_PLAN,
                wdm.QTYTAKEN        AS QTY_TAKEN
            FROM MATRLS m
            LEFT JOIN WO wo          ON wo.ID        = m.WOID
            LEFT JOIN MATRLSDET det  ON det.MATRLSID = m.ID
            LEFT JOIN WODETMAT wdm   ON wdm.ID       = det.WODETID
            LEFT JOIN ITEM i         ON i.ITEMNO     = det.ITEMNO
            WHERE {where_sql}
            ORDER BY m.RELEASEDATE DESC, m.RELEASENO, det.ID
        """, [limit, offset] + params_where)

        rows = cur.fetchall()
        con.close()

        data = []
        for row in rows:
            qty_keluar = float(row[8] or 0)
            qty_plan   = float(row[9] or 0)
            qty_taken  = float(row[10] or 0)

            # Hitung persentase
            # Jika QTYTAKEN tersedia → pakai itu
            # Jika tidak → pakai qty_keluar vs qty_plan
            if qty_plan > 0:
                if row[10] is not None:
                    pct = round((qty_taken / qty_plan) * 100, 1)
                else:
                    pct = round((qty_keluar / qty_plan) * 100, 1)
                pct = min(pct, 100.0)  # cap 100%
            else:
                pct = 0.0

            # Status berdasarkan persentase
            if pct >= 100:
                status = "Selesai"
            elif pct > 0:
                status = "Sebagian"
            else:
                status = "Belum Keluar"

            data.append({
                "no_pengeluaran":  str(row[0] or "").strip(),
                "tgl_pengeluaran": str(row[1]) if row[1] else "",
                "no_pk":           str(row[2] or "").strip(),
                "tgl_pk":          str(row[3]) if row[3] else "",
                "deskripsi":       str(row[4] or "").strip(),
                "no_barang":       str(row[5] or "").strip(),
                "deskripsi_barang":str(row[6] or "").strip(),
                "satuan":          str(row[7] or "").strip(),
                "qty_keluar":      qty_keluar,
                "qty_plan":        qty_plan,
                "persentase":      pct,
                "status":          status,
            })

        return jsonify({"data": filter_record_columns("spm", data), "total": len(data)})

    except Exception as e:
        print(f"Error api_spm: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)})

# ─── GP (Goods Production / Hasil Produksi) ──────────────────────────────────
#
# Tabel:
#   FNSHGOOD      → header GP (No Hasil Produksi, Tgl, WOID, Deskripsi)
#   FNSHGOODDET   → detail barang jadi (No Barang, Qty Jadi, UoM)  [belum tentu ada]
#   PRODRESULT    → hasil produksi aktual per WO (alternatif jika FNSHGOODDET kosong)
#   PRODRESULTDET → detail barang per hasil produksi
#   WO            → header SPK (No SPK, WOID)
#   MATRLS        → header SPM (No SPM, WOID)
#   ITEM          → deskripsi barang
#
# Qty Plan  = WODET.QUANTITY  (qty yang dipesan di SPK)
# Qty Jadi  = PRODRESULTDET.QUANTITY (qty yang sudah selesai diproduksi)
# Persentase = (qty_jadi / qty_plan) * 100

def _gp_status_condition(status):
    status_rules = {
        "Selesai": """
            (
                (COALESCE(wd.QUANTITY, 0) > 0 AND COALESCE(prd.QUANTITY, 0) >= COALESCE(wd.QUANTITY, 0))
                OR (COALESCE(wd.QUANTITY, 0) <= 0 AND COALESCE(prd.QUANTITY, 0) > 0)
            )
        """,
        "Sebagian": """
            (
                COALESCE(wd.QUANTITY, 0) > 0
                AND COALESCE(prd.QUANTITY, 0) > 0
                AND COALESCE(prd.QUANTITY, 0) < COALESCE(wd.QUANTITY, 0)
            )
        """,
        "Belum Jadi": "COALESCE(prd.QUANTITY, 0) <= 0",
    }
    return status_rules.get(status)

@app.route("/api/monitoring-gp")
@jwt_required()
def api_monitoring_gp():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    con = None
    try:
        search = request.args.get("search", "").strip()
        date_from = request.args.get("date_from", "").strip()
        date_to = request.args.get("date_to", "").strip()
        offset = max(int(request.args.get("offset", 0)), 0)
        limit = min(max(int(request.args.get("limit", 20)), 1), 200)
        skip_count = request.args.get("skip_count", "").lower() in ("1", "true", "yes")
        conditions = ["prd.ITEMNO IS NOT NULL"]
        params = []
        if date_from:
            conditions.append("pr.RESULTDATE >= ?")
            params.append(date_from)
        if date_to:
            conditions.append("pr.RESULTDATE < DATEADD(1 DAY TO CAST(? AS DATE))")
            params.append(date_to)
        if search:
            conditions.append("""(
                pr.RESULTNO CONTAINING ? OR wo.WONO CONTAINING ?
                OR prd.ITEMNO CONTAINING ? OR i.ITEMDESCRIPTION CONTAINING ?
                OR pr.DESCRIPTION CONTAINING ?
            )""")
            params.extend([search] * 5)
        where_sql = " AND ".join(conditions)
        from_sql = """
            FROM PRODRESULT pr
            JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            LEFT JOIN WO wo ON wo.ID = pr.WOID
            LEFT JOIN WODET wd ON wd.ID = prd.WODETID
            LEFT JOIN SO so ON so.SOID = wd.SOID
            LEFT JOIN ITEM i ON i.ITEMNO = prd.ITEMNO
        """
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        total = None
        if not skip_count:
            cur.execute(f"SELECT COUNT(*) {from_sql} WHERE {where_sql}", params)
            total = int(cur.fetchone()[0] or 0)
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                pr.ID, prd.ID, pr.RESULTNO, pr.RESULTDATE, wo.WONO, wo.WODATE,
                pr.DESCRIPTION, prd.ITEMNO, i.ITEMDESCRIPTION,
                prd.QUANTITY, prd.UNIT, wd.QUANTITY, prd.WODETID,
                prd.COST, wd.NOJOB,
                {_stock_code_product_expr(cur)},
                so.SONO,
                (SELECT FIRST 1
                    sd.QUANTITY * sd.UNITPRICE
                    * (1 - COALESCE(CAST(NULLIF(TRIM(sd.DISCPC), '') AS DOUBLE PRECISION), 0) / 100)
                 FROM SODET sd
                 WHERE sd.SOID = wd.SOID AND sd.ITEMNO = prd.ITEMNO
                 ORDER BY sd.SEQ)
            {from_sql}
            WHERE {where_sql}
            ORDER BY pr.RESULTDATE DESC, pr.RESULTNO DESC, prd.ID
        """, [limit + 1 if skip_count else limit, offset, *params])
        data = []
        for row in cur.fetchall():
            qty_gp = float(row[9] or 0)
            qty_spk = float(row[11] or 0)
            data.append({
                "gp_id": row[0], "gp_detail_id": row[1],
                "no_gp": str(row[2] or "").strip(),
                "tgl_gp": str(row[3])[:10] if row[3] else "",
                "no_spk": str(row[4] or "").strip(),
                "tgl_spk": str(row[5])[:10] if row[5] else "",
                "deskripsi_gp": str(row[6] or "").strip(),
                "no_barang": str(row[7] or "").strip(),
                "nama_barang": str(row[8] or "").strip(),
                "qty_gp": qty_gp, "qty_spk": qty_spk,
                "uom": str(row[10] or "").strip(),
                "wodet_id": row[12], "biaya_gp": float(row[13] or 0),
                 "no_job": str(row[14] or "").strip(),
                 "code_product": str(row[15] or "").strip(),
                 "no_pesanan": str(row[16] or "").strip(),
                 "sales_total": float(row[17]) if row[17] is not None else None,
                 "persentase": round(min(qty_gp / qty_spk * 100, 100), 1) if qty_spk > 0 else 0,
            })
        has_more = skip_count and len(data) > limit
        if skip_count:
            data = data[:limit]
        return jsonify({"data": filter_record_columns("monitoring_formula", data), "total": total, "has_more": has_more})
    except (TypeError, ValueError):
        return jsonify({"message": "Offset atau limit tidak valid"}), 400
    except Exception as exc:
        app.logger.exception("Monitoring GP gagal: %s", exc)
        return jsonify({"message": "Gagal memuat Monitoring GP"}), 500
    finally:
        if con is not None:
            con.close()


@app.route("/api/gp")
@jwt_required()
def api_gp():
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")
        offset    = int(request.args.get("offset", 0))
        limit     = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        # WHERE hanya di tabel utama — tidak include MATRLS di WHERE
        # karena MATRLS diambil via subquery untuk hindari row multiplication
        conditions   = ["prd.ITEMNO IS NOT NULL"]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(pr.RESULTNO)          CONTAINING LOWER(?)
                OR LOWER(wo.WONO)           CONTAINING LOWER(?)
                OR LOWER(prd.ITEMNO)        CONTAINING LOWER(?)
                OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
                OR LOWER(pr.DESCRIPTION)    CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search]

        if date_from:
            conditions.append("pr.RESULTDATE >= ?")
            params_where.append(date_from)
        if date_to:
            conditions.append("pr.RESULTDATE <= ?")
            params_where.append(date_to)

        status_condition = _gp_status_condition(status)
        if status_condition:
            conditions.append(status_condition)

        where_sql = " AND ".join(conditions)

        # Kolom PRODRESULTDET yang valid (dari hasil cek):
        #   ID, PRODRESULTID, WODETID, ITEMNO, QUANTITY, UNIT, UNITRATIO,
        #   PORTION, COST, WAREHOUSEID, ITEMHISTID, ITEMRESERVED1..10, NOTES
        # TIDAK ada: ITEMOVDESC, SEQ
        #
        # Qty Plan diambil dari WODET berdasarkan WODETID (lebih akurat dari ITEMNO)
        # SPM diambil via subquery untuk hindari row multiplication
        sql = f"""
            SELECT FIRST ? SKIP ?
                pr.RESULTNO,
                pr.RESULTDATE,
                wo.WONO,
                (SELECT FIRST 1 m2.RELEASENO
                 FROM MATRLS m2
                 WHERE m2.WOID = pr.WOID
                 ORDER BY m2.RELEASEDATE),
                pr.DESCRIPTION,
                prd.ITEMNO,
                i.ITEMDESCRIPTION,
                prd.QUANTITY        AS QTY_JADI,
                prd.UNIT,
                wd.QUANTITY         AS QTY_PLAN
            FROM PRODRESULT pr
            LEFT JOIN WO wo             ON wo.ID          = pr.WOID
            LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            LEFT JOIN ITEM i            ON i.ITEMNO       = prd.ITEMNO
            LEFT JOIN WODET wd          ON wd.ID          = prd.WODETID
            WHERE {where_sql}
            ORDER BY pr.RESULTDATE DESC, pr.RESULTNO, prd.ID
        """
        cur.execute(sql, [limit, offset] + params_where)
        rows = cur.fetchall()

        # Count distinct GP header
        sql_count = f"""
            SELECT COUNT(DISTINCT pr.ID)
            FROM PRODRESULT pr
            LEFT JOIN WO wo             ON wo.ID          = pr.WOID
            LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            LEFT JOIN ITEM i            ON i.ITEMNO       = prd.ITEMNO
            LEFT JOIN WODET wd          ON wd.ID          = prd.WODETID
            WHERE {where_sql}
        """
        cur.execute(sql_count, params_where)
        total_gp = int(cur.fetchone()[0] or 0)

        sql_stats = f"""
            SELECT
                SUM(CASE WHEN {_gp_status_condition("Selesai")} THEN 1 ELSE 0 END),
                SUM(CASE WHEN {_gp_status_condition("Sebagian")} THEN 1 ELSE 0 END),
                SUM(CASE WHEN {_gp_status_condition("Belum Jadi")} THEN 1 ELSE 0 END)
            FROM PRODRESULT pr
            LEFT JOIN WO wo             ON wo.ID          = pr.WOID
            LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            LEFT JOIN ITEM i            ON i.ITEMNO       = prd.ITEMNO
            LEFT JOIN WODET wd          ON wd.ID          = prd.WODETID
            WHERE {where_sql}
        """
        cur.execute(sql_stats, params_where)
        stats_row = cur.fetchone()

        con.close()

        data = []
        for row in rows:
            qty_jadi = float(row[7] or 0)
            qty_plan = float(row[9] or 0)

            if qty_plan > 0:
                pct = round(min((qty_jadi / qty_plan) * 100, 100.0), 1)
            else:
                pct = 100.0 if qty_jadi > 0 else 0.0

            if pct >= 100:
                status = "Selesai"
            elif pct > 0:
                status = "Sebagian"
            else:
                status = "Belum Jadi"

            data.append({
                "no_hasil":         str(row[0] or "").strip(),
                "tgl_hasil":        str(row[1]) if row[1] else "",
                "no_spk":           str(row[2] or "").strip(),
                "no_spm":           str(row[3] or "").strip(),
                "deskripsi":        str(row[4] or "").replace('\r\n', ' ').replace('\n', ' ').strip(),
                "no_barang":        str(row[5] or "").strip(),
                "deskripsi_barang": str(row[6] or "").strip(),
                "qty_jadi":         qty_jadi,
                "qty_plan":         qty_plan,
                "uom":              str(row[8] or "").strip(),
                "persentase":       pct,
                "status":           status,
            })

        return jsonify({
            "data":     filter_record_columns("gp", data),
            "total":    len(data),
            "total_gp": total_gp,
            "stats": {
                "selesai":  int(stats_row[0] or 0),
                "sebagian": int(stats_row[1] or 0),
                "belum":    int(stats_row[2] or 0),
            },
        })

    except Exception as e:
        print(f"Error api_gp: {e}")
        return jsonify({"data": [], "total": 0, "total_gp": 0, "error": str(e)})


@app.route("/api/gp/export")
@jwt_required()
def api_gp_export():
    """Export SEMUA data GP tanpa limit."""
    if not check_permission("spk"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions   = ["prd.ITEMNO IS NOT NULL"]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(pr.RESULTNO)          CONTAINING LOWER(?)
                OR LOWER(wo.WONO)           CONTAINING LOWER(?)
                OR LOWER(prd.ITEMNO)        CONTAINING LOWER(?)
                OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
                OR LOWER(pr.DESCRIPTION)    CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search]

        if date_from:
            conditions.append("pr.RESULTDATE >= ?")
            params_where.append(date_from)
        if date_to:
            conditions.append("pr.RESULTDATE <= ?")
            params_where.append(date_to)

        status_condition = _gp_status_condition(status)
        if status_condition:
            conditions.append(status_condition)

        where_sql = " AND ".join(conditions)

        sql = f"""
            SELECT
                pr.RESULTNO,
                pr.RESULTDATE,
                wo.WONO,
                (SELECT FIRST 1 m2.RELEASENO
                 FROM MATRLS m2
                 WHERE m2.WOID = pr.WOID
                 ORDER BY m2.RELEASEDATE),
                pr.DESCRIPTION,
                prd.ITEMNO,
                i.ITEMDESCRIPTION,
                prd.QUANTITY,
                prd.UNIT,
                wd.QUANTITY AS QTY_PLAN
            FROM PRODRESULT pr
            LEFT JOIN WO wo             ON wo.ID          = pr.WOID
            LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            LEFT JOIN ITEM i            ON i.ITEMNO       = prd.ITEMNO
            LEFT JOIN WODET wd          ON wd.ID          = prd.WODETID
            WHERE {where_sql}
            ORDER BY pr.RESULTDATE DESC, pr.RESULTNO, prd.ID
        """
        cur.execute(sql, params_where)
        rows = cur.fetchall()
        con.close()

        data = []
        for row in rows:
            qty_jadi = float(row[7] or 0)
            qty_plan = float(row[9] or 0)
            pct = round(min((qty_jadi / qty_plan) * 100, 100.0), 1) if qty_plan > 0 else (100.0 if qty_jadi > 0 else 0.0)
            data.append({
                "no_hasil":         str(row[0] or "").strip(),
                "tgl_hasil":        str(row[1]) if row[1] else "",
                "no_spk":           str(row[2] or "").strip(),
                "no_spm":           str(row[3] or "").strip(),
                "deskripsi":        str(row[4] or "").replace('\r\n', ' ').replace('\n', ' ').strip(),
                "no_barang":        str(row[5] or "").strip(),
                "deskripsi_barang": str(row[6] or "").strip(),
                "qty_jadi":         qty_jadi,
                "qty_plan":         qty_plan,
                "uom":              str(row[8] or "").strip(),
                "persentase":       pct,
                "status":           "Selesai" if pct >= 100 else ("Sebagian" if pct > 0 else "Belum Jadi"),
            })

        return jsonify({"data": filter_record_columns("gp", data), "total": len(data)})

    except Exception as e:
        print(f"Error api_gp_export: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)})


# ─── DAFTAR FPB (Faktur Penerimaan Barang / AP Invoice) ──────────────────────
#
def _build_hpp_rows(cur, date_from="", date_to="", search=""):
    production_conditions = ["prd.ITEMNO IS NOT NULL"]
    production_params = []
    sales_conditions = [
        "ar.DELIVERYORDER IS NOT NULL AND TRIM(ar.DELIVERYORDER) <> ''",
        "ar.INVOICETYPE = 1",
        "det.ITEMNO IS NOT NULL",
    ]
    sales_params = []

    if date_from:
        production_conditions.append("pr.RESULTDATE >= ?")
        production_params.append(date_from)
        sales_conditions.append("ar.INVOICEDATE >= ?")
        sales_params.append(date_from)
    if date_to:
        production_conditions.append("pr.RESULTDATE <= ?")
        production_params.append(date_to)
        sales_conditions.append("ar.INVOICEDATE <= ?")
        sales_params.append(date_to)
    if search:
        production_conditions.append("""(
            LOWER(prd.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(i.ITEMDESCRIPTION) CONTAINING LOWER(?)
        )""")
        production_params += [search, search]
        sales_conditions.append("""(
            LOWER(det.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(COALESCE(det.ITEMOVDESC, i.ITEMDESCRIPTION)) CONTAINING LOWER(?)
        )""")
        sales_params += [search, search]

    cur.execute(f"""
        SELECT
            prd.ITEMNO,
            MAX(i.ITEMDESCRIPTION),
            SUM(COALESCE(prd.QUANTITY, 0)),
            SUM(COALESCE(prd.COST, 0) * COALESCE(prd.QUANTITY, 0))
        FROM PRODRESULT pr
        LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
        LEFT JOIN ITEM i            ON i.ITEMNO = prd.ITEMNO
        WHERE {" AND ".join(production_conditions)}
        GROUP BY prd.ITEMNO
    """, production_params)

    rows_by_item = {}
    for itemno, item_name, qty_produksi, hpp_produksi_total in cur.fetchall():
        item_key = str(itemno or "").strip()
        if not item_key:
            continue
        rows_by_item[item_key] = {
            "no_barang": item_key,
            "deskripsi_barang": str(item_name or "").strip(),
            "qty_produksi": float(qty_produksi or 0),
            "qty_terjual": 0.0,
            "hpp_produksi_total": float(hpp_produksi_total or 0),
            "nilai_jual": 0.0,
        }

    cur.execute(f"""
        SELECT
            det.ITEMNO,
            MAX(COALESCE(NULLIF(TRIM(det.ITEMOVDESC), ''), i.ITEMDESCRIPTION)),
            SUM(COALESCE(det.QUANTITY, 0)),
            SUM(
                COALESCE(det.QUANTITY, 0)
                * COALESCE(det.UNITPRICE, 0)
                * (1 - COALESCE(CAST(NULLIF(TRIM(det.ITEMDISCPC), '') AS DOUBLE PRECISION), 0) / 100)
            )
        FROM ARINV ar
        LEFT JOIN ARINVDET det ON det.ARINVOICEID = ar.ARINVOICEID
        LEFT JOIN ITEM i       ON i.ITEMNO = det.ITEMNO
        WHERE {" AND ".join(sales_conditions)}
        GROUP BY det.ITEMNO
    """, sales_params)

    for itemno, item_name, qty_terjual, nilai_jual in cur.fetchall():
        item_key = str(itemno or "").strip()
        if not item_key:
            continue
        row = rows_by_item.setdefault(item_key, {
            "no_barang": item_key,
            "deskripsi_barang": str(item_name or "").strip(),
            "qty_produksi": 0.0,
            "qty_terjual": 0.0,
            "hpp_produksi_total": 0.0,
            "nilai_jual": 0.0,
        })
        if not row.get("deskripsi_barang"):
            row["deskripsi_barang"] = str(item_name or "").strip()
        row["qty_terjual"] = float(qty_terjual or 0)
        row["nilai_jual"] = float(nilai_jual or 0)

    so_conditions = ["det.ITEMNO IS NOT NULL"]
    so_params = []
    if date_from:
        so_conditions.append("so.SODATE >= ?")
        so_params.append(date_from)
    if date_to:
        so_conditions.append("so.SODATE <= ?")
        so_params.append(date_to)
    if search:
        so_conditions.append("""(
            LOWER(det.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(COALESCE(det.ITEMOVDESC, i.ITEMDESCRIPTION)) CONTAINING LOWER(?)
        )""")
        so_params += [search, search]

    cur.execute(f"""
        SELECT
            det.ITEMNO,
            MAX(COALESCE(NULLIF(TRIM(det.ITEMOVDESC), ''), i.ITEMDESCRIPTION)),
            SUM(COALESCE(NULLIF(det.QTYSHIPPED, 0), det.QUANTITY, 0)),
            SUM(
                COALESCE(NULLIF(det.QTYSHIPPED, 0), det.QUANTITY, 0)
                * COALESCE(det.UNITPRICE, 0)
                * (1 - COALESCE(CAST(NULLIF(TRIM(det.DISCPC), '') AS DOUBLE PRECISION), 0) / 100)
            )
        FROM SO so
        LEFT JOIN SODET det ON det.SOID = so.SOID
        LEFT JOIN ITEM i    ON i.ITEMNO = det.ITEMNO
        WHERE {" AND ".join(so_conditions)}
        GROUP BY det.ITEMNO
    """, so_params)

    for itemno, item_name, qty_terjual, nilai_jual in cur.fetchall():
        item_key = str(itemno or "").strip()
        if not item_key:
            continue
        row = rows_by_item.setdefault(item_key, {
            "no_barang": item_key,
            "deskripsi_barang": str(item_name or "").strip(),
            "qty_produksi": 0.0,
            "qty_terjual": 0.0,
            "hpp_produksi_total": 0.0,
            "nilai_jual": 0.0,
        })
        if row.get("qty_terjual") or row.get("nilai_jual"):
            continue
        if not row.get("deskripsi_barang"):
            row["deskripsi_barang"] = str(item_name or "").strip()
        row["qty_terjual"] = float(qty_terjual or 0)
        row["nilai_jual"] = float(nilai_jual or 0)

    data = []
    for row in rows_by_item.values():
        qty_produksi = float(row["qty_produksi"] or 0)
        qty_terjual = float(row["qty_terjual"] or 0)
        hpp_produksi_total = float(row["hpp_produksi_total"] or 0)
        nilai_jual = float(row["nilai_jual"] or 0)
        hpp_per_unit = hpp_produksi_total / qty_produksi if qty_produksi else 0
        hpp_total = hpp_per_unit * (qty_terjual if qty_terjual else qty_produksi)
        harga_jual_rata = nilai_jual / qty_terjual if qty_terjual else 0
        laba_rugi = nilai_jual - hpp_total
        margin_pct = (laba_rugi / nilai_jual * 100) if nilai_jual else 0
        status = "Laba" if laba_rugi > 0 else "Rugi" if laba_rugi < 0 else "Impas"

        data.append({
            "no_barang": row["no_barang"],
            "deskripsi_barang": row["deskripsi_barang"],
            "qty_produksi": round(qty_produksi, 4),
            "qty_terjual": round(qty_terjual, 4),
            "hpp_total": round(hpp_total, 2),
            "hpp_per_unit": round(hpp_per_unit, 2),
            "harga_jual_rata": round(harga_jual_rata, 2),
            "nilai_jual": round(nilai_jual, 2),
            "laba_rugi": round(laba_rugi, 2),
            "margin_pct": round(margin_pct, 2),
            "status": status,
        })

    return sorted(data, key=lambda item: item["laba_rugi"], reverse=True)


@app.route("/api/hpp")
@jwt_required()
def api_hpp():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        status = request.args.get("status", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data = _build_hpp_rows(cur, date_from, date_to, search)
        con.close()

        if status:
            data = [row for row in data if row["status"] == status]

        summary = {
            "total_produk": len(data),
            "qty_produksi": round(sum(row["qty_produksi"] for row in data), 4),
            "qty_terjual": round(sum(row["qty_terjual"] for row in data), 4),
            "hpp_total": round(sum(row["hpp_total"] for row in data), 2),
            "nilai_jual": round(sum(row["nilai_jual"] for row in data), 2),
            "laba_rugi": round(sum(row["laba_rugi"] for row in data), 2),
        }
        summary["margin_pct"] = round(
            (summary["laba_rugi"] / summary["nilai_jual"] * 100) if summary["nilai_jual"] else 0,
            2,
        )
        summary["status"] = "Laba" if summary["laba_rugi"] > 0 else "Rugi" if summary["laba_rugi"] < 0 else "Impas"

        return jsonify({
            "data": filter_record_columns("hpp", data[offset:offset + limit]),
            "total": len(data),
            "summary": summary,
        })
    except Exception as e:
        print(f"Error api_hpp: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)})


@app.route("/api/hpp/export")
@jwt_required()
def api_hpp_export():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        status = request.args.get("status", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data = _build_hpp_rows(cur, date_from, date_to, search)
        con.close()

        if status:
            data = [row for row in data if row["status"] == status]

        return jsonify({"data": filter_record_columns("hpp", data), "total_rows": len(data)})
    except Exception as e:
        print(f"Error api_hpp_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/hpp/debug")
@jwt_required()
def api_hpp_debug():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")

    def count_sql(cur, sql, params):
        cur.execute(sql, params)
        return int(cur.fetchone()[0] or 0)

    def sample_sql(cur, sql, params):
        cur.execute(sql, params)
        return [tuple(str(value or "").strip() for value in row) for row in cur.fetchall()]

    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        result = {
            "period": {"date_from": date_from, "date_to": date_to},
            "counts": {},
            "samples": {},
        }

        result["counts"]["sales_order_items"] = count_sql(cur, """
            SELECT COUNT(*)
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE det.ITEMNO IS NOT NULL
              AND (? = '' OR so.SODATE >= ?)
              AND (? = '' OR so.SODATE <= ?)
        """, [date_from, date_from, date_to, date_to])

        result["counts"]["delivery_order_items"] = count_sql(cur, """
            SELECT COUNT(*)
            FROM ARINV ar
            LEFT JOIN ARINVDET det ON det.ARINVOICEID = ar.ARINVOICEID
            WHERE ar.DELIVERYORDER IS NOT NULL
              AND TRIM(ar.DELIVERYORDER) <> ''
              AND det.ITEMNO IS NOT NULL
              AND (? = '' OR ar.INVOICEDATE >= ?)
              AND (? = '' OR ar.INVOICEDATE <= ?)
        """, [date_from, date_from, date_to, date_to])

        result["counts"]["production_result_items"] = count_sql(cur, """
            SELECT COUNT(*)
            FROM PRODRESULT pr
            LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            WHERE prd.ITEMNO IS NOT NULL
              AND (? = '' OR pr.RESULTDATE >= ?)
              AND (? = '' OR pr.RESULTDATE <= ?)
        """, [date_from, date_from, date_to, date_to])

        result["counts"]["itemhist_rows"] = count_sql(cur, """
            SELECT COUNT(*)
            FROM ITEMHIST h
            WHERE (? = '' OR h.TXDATE >= ?)
              AND (? = '' OR h.TXDATE <= ?)
        """, [date_from, date_from, date_to, date_to])

        result["samples"]["sales_order_items"] = sample_sql(cur, """
            SELECT FIRST 5 so.SONO, so.SODATE, det.ITEMNO, det.QUANTITY, det.QTYSHIPPED, det.UNITPRICE
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE det.ITEMNO IS NOT NULL
              AND (? = '' OR so.SODATE >= ?)
              AND (? = '' OR so.SODATE <= ?)
            ORDER BY so.SODATE DESC
        """, [date_from, date_from, date_to, date_to])

        result["samples"]["delivery_order_items"] = sample_sql(cur, """
            SELECT FIRST 5 ar.INVOICENO, ar.INVOICEDATE, det.ITEMNO, det.QUANTITY, det.UNITPRICE
            FROM ARINV ar
            LEFT JOIN ARINVDET det ON det.ARINVOICEID = ar.ARINVOICEID
            WHERE ar.DELIVERYORDER IS NOT NULL
              AND TRIM(ar.DELIVERYORDER) <> ''
              AND det.ITEMNO IS NOT NULL
              AND (? = '' OR ar.INVOICEDATE >= ?)
              AND (? = '' OR ar.INVOICEDATE <= ?)
            ORDER BY ar.INVOICEDATE DESC
        """, [date_from, date_from, date_to, date_to])

        result["samples"]["production_result_items"] = sample_sql(cur, """
            SELECT FIRST 5 pr.RESULTNO, pr.RESULTDATE, prd.ITEMNO, prd.QUANTITY, prd.COST
            FROM PRODRESULT pr
            LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            WHERE prd.ITEMNO IS NOT NULL
              AND (? = '' OR pr.RESULTDATE >= ?)
              AND (? = '' OR pr.RESULTDATE <= ?)
            ORDER BY pr.RESULTDATE DESC
        """, [date_from, date_from, date_to, date_to])

        result["samples"]["itemhist_rows"] = sample_sql(cur, """
            SELECT FIRST 5 h.TXDATE, h.TXTYPE, h.ITEMNO, h.QUANTITY, h.DESCRIPTION
            FROM ITEMHIST h
            WHERE (? = '' OR h.TXDATE >= ?)
              AND (? = '' OR h.TXDATE <= ?)
            ORDER BY h.TXDATE DESC, h.ITEMHISTID DESC
        """, [date_from, date_from, date_to, date_to])

        con.close()
        return jsonify(result)
    except Exception as e:
        print(f"Error api_hpp_debug: {e}")
        return jsonify({"error": str(e), "counts": {}, "samples": {}})


def _build_hpp_unit_map(cur, date_to=""):
    conditions = ["prd.ITEMNO IS NOT NULL", "COALESCE(prd.QUANTITY, 0) <> 0"]
    params = []
    if date_to:
        conditions.append("pr.RESULTDATE <= ?")
        params.append(date_to)

    cur.execute(f"""
        SELECT
            prd.ITEMNO,
            SUM(COALESCE(prd.COST, 0) * COALESCE(prd.QUANTITY, 0)),
            SUM(COALESCE(prd.QUANTITY, 0))
        FROM PRODRESULT pr
        LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
        WHERE {" AND ".join(conditions)}
        GROUP BY prd.ITEMNO
    """, params)

    result = {}
    for itemno, cost_total, qty_total in cur.fetchall():
        item_key = str(itemno or "").strip()
        qty = float(qty_total or 0)
        if item_key and qty:
            result[item_key] = float(cost_total or 0) / qty
    return result


def _build_hpp_trend_rows(cur, date_from="", date_to=""):
    hpp_unit_by_item = _build_hpp_unit_map(cur, date_to)

    def collect_do_rows():
        conditions = [
            "ar.DELIVERYORDER IS NOT NULL AND TRIM(ar.DELIVERYORDER) <> ''",
            "ar.INVOICETYPE = 1",
            "det.ITEMNO IS NOT NULL",
        ]
        params = []
        if date_from:
            conditions.append("ar.INVOICEDATE >= ?")
            params.append(date_from)
        if date_to:
            conditions.append("ar.INVOICEDATE <= ?")
            params.append(date_to)

        cur.execute(f"""
            SELECT
                ar.INVOICEDATE,
                det.ITEMNO,
                SUM(COALESCE(det.QUANTITY, 0)),
                SUM(
                    COALESCE(det.QUANTITY, 0)
                    * COALESCE(det.UNITPRICE, 0)
                    * (1 - COALESCE(CAST(NULLIF(TRIM(det.ITEMDISCPC), '') AS DOUBLE PRECISION), 0) / 100)
                )
            FROM ARINV ar
            LEFT JOIN ARINVDET det ON det.ARINVOICEID = ar.ARINVOICEID
            WHERE {" AND ".join(conditions)}
            GROUP BY ar.INVOICEDATE, det.ITEMNO
            ORDER BY ar.INVOICEDATE
        """, params)
        return cur.fetchall()

    def collect_so_rows():
        conditions = ["det.ITEMNO IS NOT NULL"]
        params = []
        if date_from:
            conditions.append("so.SODATE >= ?")
            params.append(date_from)
        if date_to:
            conditions.append("so.SODATE <= ?")
            params.append(date_to)

        cur.execute(f"""
            SELECT
                so.SODATE,
                det.ITEMNO,
                SUM(COALESCE(NULLIF(det.QTYSHIPPED, 0), det.QUANTITY, 0)),
                SUM(
                    COALESCE(NULLIF(det.QTYSHIPPED, 0), det.QUANTITY, 0)
                    * COALESCE(det.UNITPRICE, 0)
                    * (1 - COALESCE(CAST(NULLIF(TRIM(det.DISCPC), '') AS DOUBLE PRECISION), 0) / 100)
                )
            FROM SO so
            LEFT JOIN SODET det ON det.SOID = so.SOID
            WHERE {" AND ".join(conditions)}
            GROUP BY so.SODATE, det.ITEMNO
            ORDER BY so.SODATE
        """, params)
        return cur.fetchall()

    sales_rows = collect_do_rows()
    source = "delivery_order"
    if not sales_rows:
        sales_rows = collect_so_rows()
        source = "sales_order"

    daily = {}
    for tx_date, itemno, qty, nilai_jual in sales_rows:
        date_key = str(tx_date)[:10]
        item_key = str(itemno or "").strip()
        qty = float(qty or 0)
        nilai_jual = float(nilai_jual or 0)
        hpp_total = qty * float(hpp_unit_by_item.get(item_key, 0))

        bucket = daily.setdefault(date_key, {
            "date": date_key,
            "nilai_jual": 0.0,
            "hpp_total": 0.0,
            "laba_rugi": 0.0,
            "transaction_count": 0,
        })
        bucket["nilai_jual"] += nilai_jual
        bucket["hpp_total"] += hpp_total
        bucket["laba_rugi"] += nilai_jual - hpp_total
        bucket["transaction_count"] += 1

    if date_from and date_to:
        try:
            start_date = datetime.strptime(date_from, "%Y-%m-%d").date()
            end_date = datetime.strptime(date_to, "%Y-%m-%d").date()
            current_date = start_date
            while current_date <= end_date:
                date_key = current_date.isoformat()
                daily.setdefault(date_key, {
                    "date": date_key,
                    "nilai_jual": 0.0,
                    "hpp_total": 0.0,
                    "laba_rugi": 0.0,
                    "transaction_count": 0,
                })
                current_date += timedelta(days=1)
        except Exception as fill_error:
            print(f"Error fill hpp trend dates: {fill_error}")

    cumulative = 0.0
    rows = []
    for row in sorted(daily.values(), key=lambda item: item["date"]):
        cumulative += row["laba_rugi"]
        rows.append({
            "date": row["date"],
            "nilai_jual": round(row["nilai_jual"], 2),
            "hpp_total": round(row["hpp_total"], 2),
            "laba_rugi": round(row["laba_rugi"], 2),
            "cumulative_laba_rugi": round(cumulative, 2),
            "transaction_count": row["transaction_count"],
        })

    return rows, source


@app.route("/api/hpp/trend")
@jwt_required()
def api_hpp_trend():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        rows, source = _build_hpp_trend_rows(cur, date_from, date_to)
        try:
            aset_rows, _, _ = _build_aset_rows(cur, "", date_from, date_to, 0, 99999)
        except Exception as aset_error:
            print(f"Error hpp trend aset: {aset_error}")
            aset_rows = []
        try:
            building_rows, _, _ = _build_bangunan_rows(cur, "", date_from, date_to, 0, 99999)
        except Exception as building_error:
            print(f"Error hpp trend bangunan: {building_error}")
            building_rows = []
        expense_sources = {}
        for expense_key, builder in (
            ("salary_expense_amount", _build_beban_gaji_rows),
            ("etoll_expense_amount", _build_beban_etoll_rows),
            ("transport_expense_amount", _build_beban_transport_rows),
            ("utility_expense_amount", _build_beban_utilitas_rows),
        ):
            try:
                expense_rows, _, _ = builder(cur, "", date_from, date_to, 0, 99999)
            except Exception as expense_error:
                print(f"Error hpp trend {expense_key}: {expense_error}")
                expense_rows = []
            expense_sources[expense_key] = expense_rows
        con.close()

        aset_by_date = {}
        for aset in aset_rows:
            date_key = str(aset.get("tanggal_aktiva") or "")[:10]
            if not date_key:
                continue
            aset_by_date[date_key] = aset_by_date.get(date_key, 0) + float(aset.get("nilai_aktiva") or 0)

        building_by_date = {}
        for building in building_rows:
            date_key = str(building.get("tanggal") or "")[:10]
            if not date_key:
                continue
            building_by_date[date_key] = building_by_date.get(date_key, 0) + float(building.get("nilai") or 0)

        expenses_by_key = {}
        for expense_key, expense_rows in expense_sources.items():
            by_date = {}
            for expense in expense_rows:
                date_key = str(expense.get("tanggal") or "")[:10]
                if not date_key:
                    continue
                by_date[date_key] = by_date.get(date_key, 0) + float(expense.get("nilai") or 0)
            expenses_by_key[expense_key] = by_date

        cumulative_after_asset = 0.0
        for row in rows:
            asset_amount = round(aset_by_date.get(row["date"], 0), 2)
            building_amount = round(building_by_date.get(row["date"], 0), 2)
            row["asset_purchase_amount"] = asset_amount
            row["building_maintenance_amount"] = building_amount
            total_expense_amount = building_amount
            for expense_key, by_date in expenses_by_key.items():
                expense_amount = round(by_date.get(row["date"], 0), 2)
                row[expense_key] = expense_amount
                total_expense_amount += expense_amount
            cumulative_after_asset += float(row.get("laba_rugi") or 0) - asset_amount - total_expense_amount
            row["cumulative_after_asset"] = round(cumulative_after_asset, 2)

        return jsonify({
            "data": rows,
            "source": source,
            "summary": {
                "nilai_jual": round(sum(row["nilai_jual"] for row in rows), 2),
                "hpp_total": round(sum(row["hpp_total"] for row in rows), 2),
                "laba_rugi": round(sum(row["laba_rugi"] for row in rows), 2),
                "asset_purchase_amount": round(sum(row.get("asset_purchase_amount", 0) for row in rows), 2),
                "building_maintenance_amount": round(sum(row.get("building_maintenance_amount", 0) for row in rows), 2),
                "salary_expense_amount": round(sum(row.get("salary_expense_amount", 0) for row in rows), 2),
                "etoll_expense_amount": round(sum(row.get("etoll_expense_amount", 0) for row in rows), 2),
                "transport_expense_amount": round(sum(row.get("transport_expense_amount", 0) for row in rows), 2),
                "utility_expense_amount": round(sum(row.get("utility_expense_amount", 0) for row in rows), 2),
            },
        })
    except Exception as e:
        print(f"Error api_hpp_trend: {e}")
        return jsonify({"data": [], "summary": {}, "error": str(e)})


def _build_hpp_sales_details(cur, item_no, date_from="", date_to=""):
    hpp_unit = _build_hpp_unit_map(cur, date_to).get(item_no, 0)

    def build_rows(rows, source):
        data = []
        for row in rows:
            qty = float(row[5] or 0)
            unit_price = float(row[7] or 0)
            disc_pct = float(row[8] or 0)
            nilai_jual = qty * unit_price * (1 - disc_pct / 100)
            hpp_total = qty * float(hpp_unit or 0)
            data.append({
                "source": source,
                "no_dokumen": str(row[0] or "").strip(),
                "tanggal": str(row[1]) if row[1] else "",
                "no_customer": str(row[2] or "").strip(),
                "nama_customer": str(row[3] or "").strip(),
                "no_po_customer": str(row[4] or "").strip(),
                "qty": round(qty, 4),
                "uom": str(row[6] or "").strip(),
                "harga_jual": round(unit_price, 2),
                "disc_pct": round(disc_pct, 2),
                "nilai_jual": round(nilai_jual, 2),
                "hpp_per_unit": round(float(hpp_unit or 0), 2),
                "hpp_total": round(hpp_total, 2),
                "laba_rugi": round(nilai_jual - hpp_total, 2),
            })
        return data

    conditions = [
        "ar.DELIVERYORDER IS NOT NULL AND TRIM(ar.DELIVERYORDER) <> ''",
        "ar.INVOICETYPE = 1",
        "det.ITEMNO = ?",
    ]
    params = [item_no]
    if date_from:
        conditions.append("ar.INVOICEDATE >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("ar.INVOICEDATE <= ?")
        params.append(date_to)

    cur.execute(f"""
        SELECT
            ar.INVOICENO, ar.INVOICEDATE, pd.PERSONNO, pd.NAME,
            ar.PURCHASEORDERNO, det.QUANTITY, det.ITEMUNIT, det.UNITPRICE,
            COALESCE(CAST(NULLIF(TRIM(det.ITEMDISCPC), '') AS DOUBLE PRECISION), 0)
        FROM ARINV ar
        LEFT JOIN PERSONDATA pd ON pd.ID = ar.CUSTOMERID
        LEFT JOIN ARINVDET det ON det.ARINVOICEID = ar.ARINVOICEID
        WHERE {" AND ".join(conditions)}
        ORDER BY ar.INVOICEDATE, ar.INVOICENO
    """, params)
    data = build_rows(cur.fetchall(), "DO")
    if data:
        return data

    so_conditions = ["det.ITEMNO = ?"]
    so_params = [item_no]
    if date_from:
        so_conditions.append("so.SODATE >= ?")
        so_params.append(date_from)
    if date_to:
        so_conditions.append("so.SODATE <= ?")
        so_params.append(date_to)

    cur.execute(f"""
        SELECT
            so.SONO, so.SODATE, pd.PERSONNO, pd.NAME, so.PONO,
            COALESCE(NULLIF(det.QTYSHIPPED, 0), det.QUANTITY, 0),
            det.ITEMUNIT, det.UNITPRICE,
            COALESCE(CAST(NULLIF(TRIM(det.DISCPC), '') AS DOUBLE PRECISION), 0)
        FROM SO so
        LEFT JOIN PERSONDATA pd ON pd.ID = so.CUSTOMERID
        LEFT JOIN SODET det ON det.SOID = so.SOID
        WHERE {" AND ".join(so_conditions)}
        ORDER BY so.SODATE, so.SONO
    """, so_params)
    return build_rows(cur.fetchall(), "SO")


@app.route("/api/hpp/details")
@jwt_required()
def api_hpp_details():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        item_no = request.args.get("itemno", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        if not item_no:
            return jsonify({"data": []})

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data = _build_hpp_sales_details(cur, item_no, date_from, date_to)
        con.close()
        return jsonify({"data": data})
    except Exception as e:
        print(f"Error api_hpp_details: {e}")
        return jsonify({"data": [], "error": str(e)})


def _profit_loss_where(search, date_from, date_to):
    conditions = [
        "inv.GETFROMDO = 1",
        "inv.INVOICETYPE = 1",
        "(inv.ISDP IS NULL OR inv.ISDP = 0)",
        "do1.DELIVERYORDER = 1",
        "do1.INVOICETYPE = 1",
        "det.ITEMNO IS NOT NULL",
    ]
    params = []

    if date_from:
        conditions.append("inv.INVOICEDATE >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("inv.INVOICEDATE <= ?")
        params.append(date_to)
    if search:
        conditions.append("""(
            LOWER(inv.INVOICENO) CONTAINING LOWER(?)
            OR LOWER(do1.INVOICENO) CONTAINING LOWER(?)
            OR LOWER(so.SONO) CONTAINING LOWER(?)
            OR LOWER(det.ITEMNO) CONTAINING LOWER(?)
            OR LOWER(COALESCE(det.ITEMOVDESC, i.ITEMDESCRIPTION)) CONTAINING LOWER(?)
            OR LOWER(inv.PURCHASEORDERNO) CONTAINING LOWER(?)
            OR LOWER(pd.NAME) CONTAINING LOWER(?)
        )""")
        params += [search] * 7

    return " AND ".join(conditions), params


_PROFIT_LOSS_FROM = """
    FROM ARINV inv
    JOIN ARINVDET det ON det.USEDINSIID = inv.ARINVOICEID
    JOIN ARINV do1 ON do1.ARINVOICEID = det.ARINVOICEID
    LEFT JOIN PERSONDATA pd ON pd.ID = inv.CUSTOMERID
    LEFT JOIN SO so ON so.SOID = det.SOID
    LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
    LEFT JOIN ITEMHIST h ON h.ITEMHISTID = det.ITEMHISTID
"""

_PROFIT_LOSS_SELECT = """
    inv.INVOICENO,
    do1.INVOICENO,
    so.SONO,
    COALESCE(NULLIF(TRIM(so.PONO), ''), inv.PURCHASEORDERNO),
    inv.INVOICEDATE,
    det.ITEMNO,
    det.QUANTITY,
    det.ITEMUNIT,
    det.UNITPRICE,
    COALESCE(CAST(NULLIF(TRIM(det.ITEMDISCPC), '') AS DOUBLE PRECISION), 0),
    h.QUANTITY,
    COALESCE(NULLIF(h.COST, 0), NULLIF(h.NEWCOST, 0), 0),
    det.SEQ,
    det.ITEMHISTID,
    h.TXDATE,
    pd.NAME,
    COALESCE(NULLIF(TRIM(det.ITEMOVDESC), ''), i.ITEMDESCRIPTION),
    det.SOID,
    det.SOSEQ
"""


def _ensure_profit_loss_remarks_table():
    con = connect_dashboard_db()
    cur = con.cursor()
    if DASHBOARD_DB_KIND == "postgres":
        cur.execute("""
            CREATE TABLE IF NOT EXISTS profit_loss_remarks (
                row_key TEXT PRIMARY KEY,
                remarks TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by TEXT
            )
        """)
    else:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS profit_loss_remarks (
                row_key TEXT PRIMARY KEY,
                remarks TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by TEXT
            )
        """)
    con.commit()
    con.close()


def _get_profit_loss_remarks(row_keys):
    keys = sorted({str(key or "").strip() for key in row_keys if str(key or "").strip()})
    if not keys:
        return {}
    _ensure_profit_loss_remarks_table()
    con = connect_dashboard_db()
    cur = con.cursor()
    result = {}
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        cur.execute(f"""
            SELECT row_key, remarks
            FROM profit_loss_remarks
            WHERE row_key IN ({placeholders})
        """, chunk)
        result.update({row[0]: row[1] for row in cur.fetchall()})
    con.close()
    return result


def _save_profit_loss_remark(row_key, remarks, username=""):
    row_key = str(row_key or "").strip()
    if not row_key:
        return False
    _ensure_profit_loss_remarks_table()
    con = connect_dashboard_db()
    cur = con.cursor()
    if DASHBOARD_DB_KIND == "postgres":
        cur.execute("""
            INSERT INTO profit_loss_remarks (row_key, remarks, updated_at, updated_by)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT (row_key) DO UPDATE SET
                remarks = EXCLUDED.remarks,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = EXCLUDED.updated_by
        """, (row_key, remarks or "", username or ""))
    else:
        cur.execute("""
            INSERT INTO profit_loss_remarks (row_key, remarks, updated_at, updated_by)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(row_key) DO UPDATE SET
                remarks = excluded.remarks,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = excluded.updated_by
        """, (row_key, remarks or "", username or ""))
    con.commit()
    con.close()
    return True


def _build_hpp_production_ref_map(cur, item_nos, date_to=""):
    refs = {}
    items = sorted({str(item or "").strip() for item in item_nos if str(item or "").strip()})
    if not items:
        return refs
    for start in range(0, len(items), 300):
        chunk = items[start:start + 300]
        placeholders = ",".join("?" for _ in chunk)
        params = list(chunk)
        date_filter = ""
        if date_to:
            date_filter = "AND pr.RESULTDATE <= ?"
            params.append(date_to)
        cur.execute(f"""
            SELECT prd.ITEMNO, pr.RESULTNO, pr.RESULTDATE
            FROM PRODRESULT pr
            LEFT JOIN PRODRESULTDET prd ON prd.PRODRESULTID = pr.ID
            WHERE prd.ITEMNO IN ({placeholders})
              {date_filter}
            ORDER BY prd.ITEMNO, pr.RESULTDATE DESC, pr.RESULTNO DESC
        """, params)
        for item_no, result_no, _result_date in cur.fetchall():
            item_key = str(item_no or "").strip()
            if item_key and item_key not in refs:
                refs[item_key] = f"Produksi / GP {str(result_no or '').strip()}"
    return refs


def _profit_loss_extract_spk(description):
    match = re.search(r"\bSPK\s*:\s*([A-Z0-9][A-Z0-9\-\/.]*)", str(description or ""), re.IGNORECASE)
    return match.group(1).strip() if match else ""


def _profit_loss_fifo_ref_type(result_no="", adj_no="", penerimaan_no="", tx_type=""):
    if result_no:
        return "GP"
    if adj_no:
        return "ADJ"
    if penerimaan_no:
        return "Penerimaan"
    return str(tx_type or "FIFO").strip() or "FIFO"


def _build_fifo_hpp_detail_map(cur, fifo_rows):
    details_by_out_hist = {}
    itemhist_ids = sorted({
        str(row.get("itemhist_id") or "").strip()
        for row in fifo_rows
        if str(row.get("itemhist_id") or "").strip()
    })
    if not itemhist_ids:
        return details_by_out_hist

    for start in range(0, len(itemhist_ids), 300):
        chunk = itemhist_ids[start:start + 300]
        placeholders = ",".join("?" for _ in chunk)
        try:
            cur.execute(f"""
                SELECT
                    d.ITEMHISTID,
                    d.FID,
                    d.QUANTITY,
                    in_h.TXDATE,
                    in_h.TXTYPE,
                    COALESCE(in_h.COST, 0),
                    in_h.DESCRIPTION,
                    pr.RESULTNO,
                    ia.ADJNO,
                    ai.INVOICENO
                FROM ITEMHIST_DETAIL2 d
                JOIN ITEMHIST in_h ON in_h.ITEMHISTID = d.FID
                LEFT JOIN PRODRESULTDET prd ON prd.ITEMHISTID = in_h.ITEMHISTID
                LEFT JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
                LEFT JOIN ITADJDET iad ON iad.ITEMHISTID = in_h.ITEMHISTID
                LEFT JOIN ITEMADJ ia ON ia.ITEMADJID = iad.ITEMADJID
                LEFT JOIN APITMDET apd ON apd.ITEMHISTID = in_h.ITEMHISTID
                LEFT JOIN APINV ai ON ai.APINVOICEID = apd.APINVOICEID
                WHERE d.ITEMHISTID IN ({placeholders})
                ORDER BY d.ITEMHISTID, in_h.TXDATE, d.FID
            """, chunk)
            for (
                out_hist_id, source_hist_id, fifo_qty, txdate, tx_type, unit_cost,
                description, result_no, adj_no, penerimaan_no,
            ) in cur.fetchall():
                out_key = str(out_hist_id or "").strip()
                result_no = str(result_no or "").strip()
                adj_no = str(adj_no or "").strip()
                penerimaan_no = str(penerimaan_no or "").strip()
                ref_no = result_no or adj_no or penerimaan_no or "FIFO"
                ref_type = _profit_loss_fifo_ref_type(result_no, adj_no, penerimaan_no, tx_type)
                qty = float(fifo_qty or 0)
                cost = float(unit_cost or 0)
                details_by_out_hist.setdefault(out_key, []).append({
                    "source_itemhist_id": str(source_hist_id or "").strip(),
                    "tanggal": str(txdate) if txdate else "",
                    "ref_type": ref_type,
                    "ref_no": ref_no,
                    "no_spk": _profit_loss_extract_spk(description),
                    "qty": round(qty, 4),
                    "hpp_satuan": round(cost, 4),
                    "hpp_total": round(qty * cost, 2),
                })
        except Exception as detail_error:
            print(f"Error resolve fifo hpp detail: {detail_error}")

    summary = {}
    for out_key, details in details_by_out_hist.items():
        seen_refs = []
        seen_spks = []
        unique_details = []
        seen_detail_keys = set()
        for detail in details:
            detail_key = (
                detail.get("source_itemhist_id"),
                detail.get("ref_no"),
                detail.get("qty"),
                detail.get("hpp_total"),
            )
            if detail_key in seen_detail_keys:
                continue
            seen_detail_keys.add(detail_key)
            unique_details.append(detail)
            ref_no = str(detail.get("ref_no") or "").strip()
            spk_no = str(detail.get("no_spk") or "").strip()
            if ref_no and ref_no != "FIFO" and ref_no not in seen_refs:
                seen_refs.append(ref_no)
            if spk_no and spk_no not in seen_spks:
                seen_spks.append(spk_no)
        summary[out_key] = {
            "reff_hpp": seen_refs[0] if len(seen_refs) == 1 else "FIFO",
            "no_spk": ", ".join(seen_spks),
            "fifo_details": unique_details,
        }
    return summary


def _build_profit_loss_spm_cost_map(cur, rows, fifo_detail_by_itemhist=None):
    """Allocate actual SPM material issue costs to linked sales invoice lines.

    SPM expense is exposed as an HPP component. The existing finished-goods
    ITEMHIST HPP can already include this cost, so callers must not add it to
    HPP a second time.
    """
    fifo_detail_by_itemhist = fifo_detail_by_itemhist or {}
    sales = []
    order_item_pairs = set()
    for row in rows:
        so_id = row[17] if len(row) > 17 else None
        item_no = str(row[5] or "").strip()
        if not so_id or not item_no:
            continue
        try:
            so_id = int(so_id)
        except (TypeError, ValueError):
            continue
        row_key = "|".join([
            str(row[0] or "").strip(), str(row[1] or "").strip(),
            str(row[12] or "").strip(), str(row[13] or "").strip(), item_no,
        ])
        so_seq = row[18] if len(row) > 18 else None
        try:
            so_seq = int(so_seq) if so_seq is not None else None
        except (TypeError, ValueError):
            so_seq = None
        sales.append({
            "row_key": row_key,
            "so_id": so_id,
            "so_seq": so_seq,
            "item_no": item_no,
            "date": row[4],
            "qty": abs(float(row[6] or 0)),
            "itemhist_id": str(row[13] or "").strip() if len(row) > 13 else "",
        })
        order_item_pairs.add((so_id, item_no))
    if not sales:
        return {}

    jobs_by_pair = {}
    pairs = sorted(order_item_pairs)
    for start in range(0, len(pairs), 150):
        chunk = pairs[start:start + 150]
        pair_where = " OR ".join("(w.SOID = ? AND w.ITEMNO = ?)" for _ in chunk)
        pair_params = [value for pair in chunk for value in pair]
        cur.execute(f"""
            SELECT w.ID, w.SOID, w.SOSEQ, w.ITEMNO, COALESCE(w.QUANTITY, 0)
            FROM WODET w
            WHERE {pair_where}
        """, pair_params)
        for wodet_id, so_id, so_seq, item_no, planned_qty in cur.fetchall():
            pair = (int(so_id or 0), str(item_no or "").strip())
            jobs_by_pair.setdefault(pair, []).append({
                "id": int(wodet_id or 0),
                "so_seq": int(so_seq) if so_seq is not None else None,
                "qty": float(planned_qty or 0),
            })

    matched_jobs_by_sale = {}
    job_ids = set()
    for sale in sales:
        jobs = jobs_by_pair.get((sale["so_id"], sale["item_no"]), [])
        exact = [job for job in jobs if sale["so_seq"] is not None and job["so_seq"] == sale["so_seq"]]
        matches = exact or [job for job in jobs if job["so_seq"] is None]
        if not matches:
            continue
        matched_jobs_by_sale[sale["row_key"]] = matches
        job_ids.update(job["id"] for job in matches if job["id"])

    # Some sales are fulfilled from existing finished-goods stock, so their
    # current SO has no linked SPK. In that case, use the SPK recorded by the
    # FIFO trail for the sold ITEMHIST layer to find the original production.
    fifo_source_pairs = set()
    fifo_sources_by_sale = {}
    for sale in sales:
        fifo_info = fifo_detail_by_itemhist.get(sale["itemhist_id"], {})
        grouped_sources = {}
        for detail in fifo_info.get("fifo_details", []):
            source_spk = str(detail.get("no_spk") or "").strip()
            if not source_spk:
                continue
            grouped_sources[source_spk] = grouped_sources.get(source_spk, 0.0) + abs(float(detail.get("qty") or 0))
            fifo_source_pairs.add((source_spk, sale["item_no"]))
        fifo_sources_by_sale[sale["row_key"]] = grouped_sources

    fifo_jobs_by_pair = {}
    sorted_fifo_pairs = sorted(fifo_source_pairs)
    for start in range(0, len(sorted_fifo_pairs), 150):
        chunk = sorted_fifo_pairs[start:start + 150]
        pair_where = " OR ".join("(wo.WONO = ? AND w.ITEMNO = ?)" for _ in chunk)
        pair_params = [value for pair in chunk for value in pair]
        cur.execute(f"""
            SELECT w.ID, wo.WONO, w.ITEMNO, COALESCE(w.QUANTITY, 0)
            FROM WO wo
            JOIN WODET w ON w.WOID = wo.ID
            WHERE {pair_where}
        """, pair_params)
        for wodet_id, spk_no, item_no, planned_qty in cur.fetchall():
            pair = (str(spk_no or "").strip(), str(item_no or "").strip())
            job = {
                "id": int(wodet_id or 0),
                "qty": float(planned_qty or 0),
            }
            fifo_jobs_by_pair.setdefault(pair, []).append(job)
            if job["id"]:
                job_ids.add(job["id"])

    fifo_jobs_by_sale = {}
    for sale in sales:
        sources = []
        for source_spk, source_qty in fifo_sources_by_sale.get(sale["row_key"], {}).items():
            jobs = fifo_jobs_by_pair.get((source_spk, sale["item_no"]), [])
            if jobs:
                sources.append({"qty": source_qty, "jobs": jobs})
        if sources:
            fifo_jobs_by_sale[sale["row_key"]] = sources
    if not job_ids:
        return {}

    release_costs = {}
    sorted_job_ids = sorted(job_ids)
    for start in range(0, len(sorted_job_ids), 300):
        chunk = sorted_job_ids[start:start + 300]
        cur.execute(f"""
            SELECT x.target_wodet_id, x.release_date, x.release_no,
                   SUM(ABS(COALESCE(h.COST, 0)))
            FROM (
                SELECT md.ID AS detail_id, md.WODETID AS target_wodet_id,
                       m.RELEASEDATE AS release_date, m.RELEASENO AS release_no,
                       md.ITEMHISTID AS itemhist_id
                FROM MATRLSDET md
                JOIN MATRLS m ON m.ID = md.MATRLSID
                WHERE md.WODETID IN ({_build_in_clause(chunk)})

                UNION

                SELECT md.ID AS detail_id, wm.WODETID AS target_wodet_id,
                       m.RELEASEDATE AS release_date, m.RELEASENO AS release_no,
                       md.ITEMHISTID AS itemhist_id
                FROM MATRLSDET md
                JOIN MATRLS m ON m.ID = md.MATRLSID
                JOIN WODETMAT wm ON wm.ID = md.WODETID
                WHERE wm.WODETID IN ({_build_in_clause(chunk)})
            ) x
            LEFT JOIN ITEMHIST h ON h.ITEMHISTID = x.itemhist_id
            GROUP BY x.target_wodet_id, x.release_date, x.release_no
            ORDER BY x.target_wodet_id, x.release_date, x.release_no
        """, chunk + chunk)
        for wodet_id, release_date, release_no, cost in cur.fetchall():
            release_costs.setdefault(int(wodet_id or 0), []).append((release_date, str(release_no or "").strip(), float(cost or 0)))

    result = {}
    for sale in sales:
        fifo_sources = fifo_jobs_by_sale.get(sale["row_key"], [])
        if fifo_sources:
            allocated = 0.0
            release_numbers = []
            for source in fifo_sources:
                jobs = source["jobs"]
                planned_qty = sum(job["qty"] for job in jobs)
                release_total = 0.0
                for job in jobs:
                    for release_date, release_no, cost in release_costs.get(job["id"], []):
                        if sale["date"] and release_date and release_date > sale["date"]:
                            continue
                        release_total += cost
                        if release_no and release_no not in release_numbers:
                            release_numbers.append(release_no)
                if planned_qty:
                    allocated += release_total * float(source["qty"] or 0) / planned_qty
            result[sale["row_key"]] = {
                "cost": round(allocated, 2),
                "release_numbers": release_numbers,
            }
            continue

        jobs = matched_jobs_by_sale.get(sale["row_key"])
        if not jobs:
            continue
        planned_qty = sum(job["qty"] for job in jobs)
        release_total = 0.0
        release_numbers = []
        for job in jobs:
            for release_date, release_no, cost in release_costs.get(job["id"], []):
                if sale["date"] and release_date and release_date > sale["date"]:
                    continue
                release_total += cost
                if release_no and release_no not in release_numbers:
                    release_numbers.append(release_no)
        allocated = release_total * sale["qty"] / planned_qty if planned_qty else 0.0
        result[sale["row_key"]] = {
            "cost": round(allocated, 2),
            "release_numbers": release_numbers,
        }
    return result


def _build_profit_loss_formula_cost_map(cur, rows):
    """Estimate sold formula cost from active BOM component details.

    Use the same component-level material price resolution as the Material and
    Production export sheets instead of the potentially stale BOM header totals.
    """
    item_nos = sorted({str(row[5] or "").strip() for row in rows if str(row[5] or "").strip()})
    if not item_nos:
        return {}

    result = {}
    for start in range(0, len(item_nos), 100):
        chunk = item_nos[start:start + 100]
        formula_work_rows = [
            {
                "wodet_id": -(start + index + 1),
                "no_spk": "",
                "item_no": item_no,
                "qty_spk": 0,
                "item_name": "",
            }
            for index, item_no in enumerate(chunk)
        ]
        component_maps = _fetch_material_maps_batch(cur, formula_work_rows)
        for work_row in formula_work_rows:
            item_no = work_row["item_no"]
            formula = component_maps.get(work_row["wodet_id"], {})
            material_cost = sum(
                float(component.get("cost") or 0)
                for component in (formula.get("formula_map") or {}).values()
            )
            production_cost = sum(
                float(component.get("cost") or 0)
                for component in (formula.get("formula_production_map") or {}).values()
            )
            result[item_no] = {
                "unit_batch_cost": material_cost + production_cost,
                "qty_build": float(formula.get("qty_build") or 1) or 1,
                "no_formula": str(formula.get("no_formula") or "").strip(),
            }
    return result


def _build_profit_loss_rows(rows, hpp_unit_by_item=None, production_ref_by_item=None, remarks_by_key=None, fifo_detail_by_itemhist=None, spm_cost_by_row_key=None, formula_cost_by_item=None):
    hpp_unit_by_item = hpp_unit_by_item or {}
    production_ref_by_item = production_ref_by_item or {}
    remarks_by_key = remarks_by_key or {}
    fifo_detail_by_itemhist = fifo_detail_by_itemhist or {}
    spm_cost_by_row_key = spm_cost_by_row_key or {}
    formula_cost_by_item = formula_cost_by_item or {}
    data = []
    for row in rows:
        item_no = str(row[5] or "").strip()
        qty = float(row[6] or 0)
        harga_satuan = float(row[8] or 0)
        disc_pct = float(row[9] or 0)
        hist_qty = abs(float(row[10] or 0))
        hist_cost = float(row[11] or 0)
        seq = str(row[12] or "").strip()
        itemhist_id = str(row[13] or "").strip()
        row_key = "|".join([
            str(row[0] or "").strip(),
            str(row[1] or "").strip(),
            seq,
            itemhist_id,
            item_no,
        ])
        spm_info = spm_cost_by_row_key.get(row_key) or {}
        formula_info = formula_cost_by_item.get(item_no)
        biaya_formula = (
            formula_info["unit_batch_cost"] * abs(qty) / formula_info["qty_build"]
            if formula_info else None
        )
        jumlah = qty * harga_satuan * (1 - disc_pct / 100)
        if hist_cost and hist_qty and abs(hist_qty - abs(qty)) > 0.0001:
            hpp = hist_cost * (abs(qty) / hist_qty)
            fifo_info = fifo_detail_by_itemhist.get(itemhist_id, {})
            reff_hpp = fifo_info.get("reff_hpp") or "FIFO"
        elif hist_cost:
            hpp = hist_cost
            fifo_info = fifo_detail_by_itemhist.get(itemhist_id, {})
            reff_hpp = fifo_info.get("reff_hpp") or "FIFO"
        else:
            hpp = qty * float(hpp_unit_by_item.get(item_no, 0) or 0)
            reff_hpp = production_ref_by_item.get(item_no) or "Produksi"
            fifo_info = {}
        laba_rugi = jumlah - hpp
        persen = (laba_rugi / jumlah * 100) if jumlah else 0
        biaya_pengeluaran_spm = spm_info.get("cost")
        biaya_pengeluaran_sumber = "SPM" if spm_info.get("release_numbers") else ""
        if not biaya_pengeluaran_sumber and fifo_info.get("fifo_details"):
            # When FIFO identifies a real source transaction but no SPM is
            # linked, expose that transaction's allocated cost as a fallback.
            biaya_pengeluaran_spm = round(sum(
                float(detail.get("hpp_total") or 0)
                for detail in fifo_info["fifo_details"]
            ), 2)
            biaya_pengeluaran_sumber = "FIFO"

        data.append({
            "row_key": row_key,
            "customer": str(row[15] or "").strip(),
            "no_faktur": str(row[0] or "").strip(),
            "no_do": str(row[1] or "").strip(),
            "no_so": str(row[2] or "").strip(),
            "no_po": str(row[3] or "").strip(),
            "tgl_faktur": str(row[4]) if row[4] else "",
            "no_barang": item_no,
            "code_product": str(row[19] or "").strip() if len(row) > 19 else "",
            "deskripsi_barang": str(row[16] or "").strip(),
            "qty": round(qty, 4),
            "satuan": str(row[7] or "").strip(),
            "harga_satuan": round(harga_satuan, 2),
            "jumlah": round(jumlah, 2),
            "hpp": round(hpp, 2),
            "biaya_formula": round(biaya_formula, 2) if biaya_formula is not None else None,
            "no_formula": formula_info.get("no_formula", "") if formula_info else "",
            "biaya_pengeluaran_spm": biaya_pengeluaran_spm,
            "biaya_pengeluaran_sumber": biaya_pengeluaran_sumber,
            "no_pengeluaran_spm": ", ".join(spm_info.get("release_numbers") or []),
            "laba_rugi": round(laba_rugi, 2),
            "persen": round(persen, 2),
            "reff_hpp": reff_hpp,
            "no_spk": fifo_info.get("no_spk") or "",
            "fifo_details": fifo_info.get("fifo_details") or [],
            "remarks": remarks_by_key.get(row_key, ""),
        })
    return data


def _profit_loss_summary(rows):
    total_jumlah = round(sum(float(row.get("jumlah") or 0) for row in rows), 2)
    total_hpp = round(sum(float(row.get("hpp") or 0) for row in rows), 2)
    laba_rugi = round(total_jumlah - total_hpp, 2)
    return {
        "total_rows": len(rows),
        "total_qty": round(sum(float(row.get("qty") or 0) for row in rows), 4),
        "total_jumlah": total_jumlah,
        "total_hpp": total_hpp,
        "total_biaya_formula": round(sum(float(row.get("biaya_formula") or 0) for row in rows), 2),
        "rows_with_formula": sum(1 for row in rows if row.get("biaya_formula") is not None),
        "total_biaya_pengeluaran_spm": round(sum(float(row.get("biaya_pengeluaran_spm") or 0) for row in rows), 2),
        "rows_with_spm": sum(1 for row in rows if row.get("biaya_pengeluaran_spm") is not None),
        "laba_rugi": laba_rugi,
        "margin_pct": round((laba_rugi / total_jumlah * 100) if total_jumlah else 0, 2),
    }


def _allocate_profit_loss_export_total(rows, total, target_key, weight_key):
    """Split a sale-level total across detail rows without repeating it."""
    if not rows:
        return
    total = round(float(total or 0), 2)
    weights = [max(float(row.get(weight_key) or 0), 0) for row in rows]
    weight_total = sum(weights)
    if weight_total <= 0:
        weights = [1.0] * len(rows)
        weight_total = float(len(rows))
    remaining = total
    for index, row in enumerate(rows):
        if index == len(rows) - 1:
            amount = remaining
        else:
            amount = round(total * weights[index] / weight_total, 2)
            remaining = round(remaining - amount, 2)
        row[target_key] = amount


def _filter_profit_loss_margin(rows, margin_filter=""):
    if margin_filter == "negative":
        return [row for row in rows if float(row.get("persen") or 0) < 0]
    if margin_filter == "positive":
        return [row for row in rows if float(row.get("persen") or 0) > 0]
    return rows


def _fetch_profit_loss_rows(cur, search="", date_from="", date_to="", offset=0, limit=None, margin_filter=""):
    where_sql, params = _profit_loss_where(search, date_from, date_to)
    hpp_unit_by_item = _build_hpp_unit_map(cur, date_to)
    production_ref_by_item = {}
    paging_sql = ""
    paging_params = []
    if limit is not None:
        paging_sql = "FIRST ? SKIP ?"
        paging_params = [limit, offset]

    cur.execute(f"""
        SELECT {paging_sql}
            {_PROFIT_LOSS_SELECT}
            , {_stock_code_product_expr(cur)}
            {_PROFIT_LOSS_FROM}
        WHERE {where_sql}
        ORDER BY inv.INVOICEDATE DESC, inv.INVOICENO, do1.INVOICENO, det.SEQ
    """, paging_params + params)
    raw_rows = cur.fetchall()
    formula_cost_by_item = _build_profit_loss_formula_cost_map(cur, raw_rows)
    production_ref_by_item = _build_hpp_production_ref_map(cur, [row[5] for row in raw_rows], date_to)
    fifo_detail_by_itemhist = _build_fifo_hpp_detail_map(cur, [
        {
            "itemhist_id": row[13],
            "item_no": row[5],
            "hist_cost": row[11],
            "txdate": row[14],
        }
        for row in raw_rows
        if row[13] and row[11]
    ])
    spm_cost_by_row_key = _build_profit_loss_spm_cost_map(cur, raw_rows, fifo_detail_by_itemhist)
    preview_rows = _build_profit_loss_rows(raw_rows, hpp_unit_by_item, production_ref_by_item, {}, fifo_detail_by_itemhist, spm_cost_by_row_key, formula_cost_by_item)
    remarks_by_key = _get_profit_loss_remarks([row["row_key"] for row in preview_rows])
    rows = _build_profit_loss_rows(raw_rows, hpp_unit_by_item, production_ref_by_item, remarks_by_key, fifo_detail_by_itemhist, spm_cost_by_row_key, formula_cost_by_item)
    return _filter_profit_loss_margin(rows, margin_filter)


@app.route("/api/analisis-pembelian-material")
@jwt_required()
def api_analisis_pembelian_material():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    con = None
    try:
        search = request.args.get("search", "").strip()
        date_from = request.args.get("date_from", "").strip()
        date_to = request.args.get("date_to", "").strip()
        offset = max(int(request.args.get("offset", 0)), 0)
        limit = min(max(int(request.args.get("limit", 20)), 1), 100)
        if not date_from or not date_to:
            return jsonify({"message": "Periode tanggal wajib dipilih"}), 400

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        conditions = ["det.ITEMNO IS NOT NULL", "ai.INVOICEDATE >= ?", "ai.INVOICEDATE < DATEADD(1 DAY TO CAST(? AS DATE))"]
        params = [date_from, date_to]
        if search:
            conditions.append("""(
                ai.INVOICENO CONTAINING ? OR ai.NOFORM CONTAINING ?
                OR pd.PERSONNO CONTAINING ? OR pd.NAME CONTAINING ?
                OR det.ITEMNO CONTAINING ? OR det.ITEMOVDESC CONTAINING ?
                OR i.ITEMDESCRIPTION CONTAINING ?
            )""")
            params.extend([search] * 7)
        where_sql = " AND ".join(conditions)
        cur.execute(f"""
            SELECT COUNT(*)
            FROM APINV ai
            JOIN APITMDET det ON det.APINVOICEID = ai.APINVOICEID
            LEFT JOIN PERSONDATA pd ON pd.ID = ai.VENDORID
            LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
            WHERE {where_sql}
        """, params)
        total_rows = int(cur.fetchone()[0] or 0)
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                ai.INVOICENO, ai.NOFORM, ai.INVOICEDATE,
                pd.PERSONNO, pd.NAME, ai.DESCRIPTION,
                det.ITEMNO, COALESCE(NULLIF(TRIM(det.ITEMOVDESC), ''), i.ITEMDESCRIPTION),
                det.QUANTITY, det.ITEMUNIT, det.UNITPRICE,
                CAST(det.ITEMDISCPC AS VARCHAR(50)),
                det.SEQ
            FROM APINV ai
            JOIN APITMDET det ON det.APINVOICEID = ai.APINVOICEID
            LEFT JOIN PERSONDATA pd ON pd.ID = ai.VENDORID
            LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
            WHERE {where_sql}
            ORDER BY ai.INVOICEDATE DESC, ai.INVOICENO DESC, det.SEQ
        """, [limit, offset, *params])
        rows = []
        for row in cur.fetchall():
            quantity = float(row[8] or 0)
            unit_price = float(row[10] or 0)
            raw_discount = str(row[11] or "").strip()
            discount = 0.0
            discount_status = "OK"
            try:
                if raw_discount:
                    discount = float(raw_discount.replace(",", "."))
            except (TypeError, ValueError):
                discount = None
                discount_status = "Perlu cek nilai diskon"
            rows.append({
                "no_pembelian": str(row[0] or "").strip(),
                "no_formulir": str(row[1] or "").strip(),
                "tanggal": str(row[2])[:10] if row[2] else "",
                "no_pemasok": str(row[3] or "").strip(),
                "nama_pemasok": str(row[4] or "").strip(),
                "deskripsi_transaksi": str(row[5] or "").strip(),
                "no_material": str(row[6] or "").strip(),
                "nama_material": str(row[7] or "").strip(),
                "qty": quantity,
                "unit": str(row[9] or "").strip(),
                "harga_satuan": unit_price,
                "diskon_persen": discount,
                "diskon_asli": raw_discount,
                "status_perhitungan": discount_status,
                "total": quantity * unit_price * (1 - discount / 100) if discount is not None else None,
            })
        return jsonify({
            "data": rows, "total": total_rows,
            "offset": offset, "limit": limit,
        })
    except (TypeError, ValueError):
        return jsonify({"message": "Offset, limit, atau parameter tanggal tidak valid"}), 400
    except Exception as exc:
        app.logger.exception("Analisis pembelian material gagal: %s", exc)
        return jsonify({"message": "Gagal memuat analisis pembelian material"}), 500
    finally:
        if con is not None:
            con.close()


@app.route("/api/profit-loss")
@jwt_required()
def api_profit_loss():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        margin_filter = request.args.get("margin_filter", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))

        con = connect_easy_db()
        cur = con.cursor()

        all_rows = _fetch_profit_loss_rows(cur, search, date_from, date_to, margin_filter=margin_filter)
        page_rows = all_rows[offset:offset + limit]
        con.close()

        return jsonify({
            "data": filter_record_columns("profit_loss", page_rows),
            "total": len(all_rows),
            "summary": _profit_loss_summary(all_rows),
        })
    except Exception as e:
        print(f"Error api_profit_loss: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)})


@app.route("/api/profit-loss/export")
@jwt_required()
def api_profit_loss_export():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        margin_filter = request.args.get("margin_filter", "")

        con = connect_easy_db()
        cur = con.cursor()
        rows = _fetch_profit_loss_rows(cur, search, date_from, date_to, margin_filter=margin_filter)
        con.close()

        return jsonify({
            "data": filter_record_columns("profit_loss", rows),
            "total_rows": len(rows),
            "summary": _profit_loss_summary(rows),
        })
    except Exception as e:
        print(f"Error api_profit_loss_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "summary": {}, "error": str(e)})


@app.route("/api/profit-loss/export-details", methods=["POST"])
@jwt_required()
def api_profit_loss_export_details():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    con = None
    try:
        payload = request.get_json(silent=True) or {}
        requested_rows = payload.get("rows") or []
        if not isinstance(requested_rows, list) or len(requested_rows) > 10000:
            return jsonify({"message": "Daftar baris export tidak valid"}), 400

        row_keys = [str(row.get("row_key") or "") for row in requested_rows if row.get("row_key")]
        if not row_keys:
            return jsonify({"material_rows": [], "production_rows": []})

        # Rebuild the same HPP/FIFO source map as Profit & Loss, restricted to
        # exactly the invoice lines included in the export.
        itemhist_ids = sorted({
            key.split("|")[3]
            for key in row_keys
            if len(key.split("|")) >= 5 and key.split("|")[3]
        })
        con = connect_easy_db()
        cur = con.cursor()
        selected_keys = set(row_keys)
        filtered_rows = []
        for start in range(0, len(itemhist_ids), 300):
            id_chunk = itemhist_ids[start:start + 300]
            cur.execute(f"""
                SELECT {_PROFIT_LOSS_SELECT}, {_stock_code_product_expr(cur)}
                {_PROFIT_LOSS_FROM}
                WHERE det.ITEMHISTID IN ({_build_in_clause(id_chunk)})
                ORDER BY inv.INVOICEDATE, inv.INVOICENO, do1.INVOICENO, det.SEQ
            """, id_chunk)
            filtered_rows.extend(row for row in cur.fetchall() if "|".join([
                str(row[0] or "").strip(), str(row[1] or "").strip(),
                str(row[12] or "").strip(), str(row[13] or "").strip(),
                str(row[5] or "").strip(),
            ]) in selected_keys)
        fifo_details = _build_fifo_hpp_detail_map(cur, [
            {"itemhist_id": row[13], "item_no": row[5], "hist_cost": row[11], "txdate": row[14]}
            for row in filtered_rows if row[13] and row[11]
        ])
        spm_costs = _build_profit_loss_spm_cost_map(cur, filtered_rows, fifo_details)
        requested_by_key = {
            str(sale.get("row_key") or ""): sale
            for sale in requested_rows
            if sale.get("row_key")
        }
        source_by_row = {}
        all_spks = set()
        for row in filtered_rows:
            item_no = str(row[5] or "").strip()
            itemhist_id = str(row[13] or "").strip()
            row_key = "|".join([
                str(row[0] or "").strip(), str(row[1] or "").strip(),
                str(row[12] or "").strip(), itemhist_id, item_no,
            ])
            fifo_info = fifo_details.get(itemhist_id, {})
            detail_rows = fifo_info.get("fifo_details") or []
            source_spks = list(dict.fromkeys(
                str(detail.get("no_spk") or "").strip()
                for detail in detail_rows if str(detail.get("no_spk") or "").strip()
            ))
            fifo_qty_by_spk = {}
            for detail in detail_rows:
                detail_spk = str(detail.get("no_spk") or "").strip()
                if detail_spk:
                    fifo_qty_by_spk[detail_spk] = fifo_qty_by_spk.get(detail_spk, 0.0) + abs(float(detail.get("qty") or 0))
            gp_refs = list(dict.fromkeys(
                str(detail.get("ref_no") or "").strip()
                for detail in detail_rows
                if detail.get("ref_type") == "GP" and str(detail.get("ref_no") or "").strip()
            ))
            all_spks.update(source_spks)
            source_by_row[row_key] = {
                "item_no": item_no,
                "item_name": str(row[16] or "").strip(),
                "qty": abs(float(row[6] or 0)),
                "no_spk": source_spks,
                "fifo_qty_by_spk": fifo_qty_by_spk,
                "gp_refs": gp_refs,
                "hpp": float((requested_by_key.get(row_key) or {}).get("hpp") or 0),
                "spm": spm_costs.get(row_key, {}).get("cost"),
                "biaya_formula": float((requested_by_key.get(row_key) or {}).get("biaya_formula") or 0),
                "biaya_pengeluaran_spm": float((requested_by_key.get(row_key) or {}).get("biaya_pengeluaran_spm") or 0),
            }

        work_rows = []
        if all_spks:
            cur.execute(f"""
                SELECT w.ID, wo.WONO, w.ITEMNO, COALESCE(w.QUANTITY, 0),
                       COALESCE(i.ITEMDESCRIPTION, w.JOBDESCRIPTION),
                       (SELECT FIRST 1 so.PONO FROM SO so WHERE so.SOID = w.SOID),
                       (SELECT FIRST 1 so.SONO FROM SO so WHERE so.SOID = w.SOID)
                FROM WO wo
                JOIN WODET w ON w.WOID = wo.ID
                LEFT JOIN ITEM i ON i.ITEMNO = w.ITEMNO
                WHERE wo.WONO IN ({_build_in_clause(sorted(all_spks))})
            """, sorted(all_spks))
            for wodet_id, spk, item_no, qty, item_name, po, so in cur.fetchall():
                work_rows.append({
                    "wodet_id": int(wodet_id or 0), "no_spk": str(spk or "").strip(),
                    "item_no": str(item_no or "").strip(), "qty_spk": float(qty or 0),
                    "item_name": str(item_name or "").strip(),
                    "no_po": str(po or "").strip(), "no_pesanan": str(so or "").strip(),
                })
        work_ids = [row["wodet_id"] for row in work_rows]
        maps_by_id = _fetch_material_maps_batch(cur, work_rows) if work_rows else {}
        available_spk_item_pairs = {
            (row["no_spk"], row["item_no"])
            for row in work_rows
        }
        formula_fallback_items = set()
        for row_key, source in source_by_row.items():
            fifo_info = fifo_details.get(str(row_key.split("|")[3]), {})
            layers = fifo_info.get("fifo_details") or []
            if not layers or any(
                (str(layer.get("no_spk") or "").strip(), source["item_no"]) not in available_spk_item_pairs
                for layer in layers
            ):
                formula_fallback_items.add(source["item_no"])
        formula_maps_by_item = {}
        fallback_work_rows = [
            {
                "wodet_id": -(index + 1),
                "no_spk": "",
                "item_no": item_no,
                "qty_spk": 0,
                "item_name": "",
            }
            for index, item_no in enumerate(sorted(formula_fallback_items))
        ]
        if fallback_work_rows:
            fallback_maps = _fetch_material_maps_batch(cur, fallback_work_rows)
            formula_maps_by_item = {
                row["item_no"]: fallback_maps.get(row["wodet_id"], {})
                for row in fallback_work_rows
            }

        material_rows = []
        production_rows = []
        for sale in requested_rows:
            row_key = str(sale.get("row_key") or "")
            source = source_by_row.get(row_key)
            if not source:
                source_context = {
                    "no": (requested_by_key.get(row_key) or {}).get("no"),
                    "row_key": row_key,
                    "no_faktur": sale.get("no_faktur"),
                    "no_barang_jadi": sale.get("no_barang"),
                    "deskripsi_barang_jadi": sale.get("deskripsi_barang"),
                    "qty_terjual": sale.get("qty"),
                    "hpp_terjual": 0,
                    "status_sumber": "Tidak ditemukan jejak ITEMHIST/FIFO untuk rincian HPP",
                }
                material_rows.append(source_context)
                production_rows.append(source_context)
                continue
            matching_jobs = [
                job for job in work_rows
                if job["no_spk"] in source["no_spk"] and job["item_no"] == source["item_no"]
            ] if source["no_spk"] else []

            sold_qty = float(source["qty"] or 0)
            fifo_info = fifo_details.get(str(row_key.split("|")[3]), {})
            fifo_layers = fifo_info.get("fifo_details") or []
            gp_ref = ", ".join(source["gp_refs"])
            common = {
                "no": sale.get("no"),
                "row_key": row_key, "no_faktur": sale.get("no_faktur"),
                "tgl_faktur": sale.get("tgl_faktur"), "no_do": sale.get("no_do"),
                "no_so": sale.get("no_so"), "no_po": sale.get("no_po"),
                "no_barang_jadi": source["item_no"], "deskripsi_barang_jadi": source["item_name"],
                "qty_terjual": sold_qty,
                "reff_hpp_fifo": gp_ref, "no_spk": ", ".join(source["no_spk"]),
                "status_sumber": "HPP mengikuti layer FIFO Easy; biaya SPK aktual diprorata menurut qty layer dan selisih tetap ditampilkan; Formula/BOM adalah estimasi",
            }
            sale_material_rows = []
            sale_production_rows = []

            def append_formula_estimate_rows(allocated_qty, layer=None):
                formula_maps = formula_maps_by_item.get(source["item_no"], {})
                qty_build = float(formula_maps.get("qty_build") or 1) or 1
                ratio = float(allocated_qty or 0) / qty_build
                layer_spk = str((layer or {}).get("no_spk") or "").strip()
                layer_ref = str((layer or {}).get("ref_no") or "").strip()
                layer_qty = abs(float((layer or {}).get("qty") or allocated_qty or 0))
                layer_unit_cost = float((layer or {}).get("hpp_satuan") or 0)
                for material_no, component in sorted((formula_maps.get("formula_map") or {}).items()):
                    sale_material_rows.append({
                        **common, "no_spk": layer_spk, "reff_hpp_fifo": layer_ref or gp_ref,
                        "qty_layer_fifo": layer_qty if layer else None,
                        "hpp_satuan_fifo": layer_unit_cost if layer else None,
                        "material_no": material_no,
                        "material_name": component.get("name", ""),
                        "formula_qty_per_spk": float(component.get("qty") or 0) * ratio,
                        "qty_material_untuk_penjualan": float(component.get("qty") or 0) * ratio,
                        "unit": component.get("unit", ""),
                        "formula_cost_per_spk": float(component.get("cost") or 0),
                        "biaya_formula_untuk_penjualan": float(component.get("cost") or 0) * ratio,
                        "biaya_material_untuk_penjualan": 0,
                        "hpp_terjual": 0,
                        "sumber_biaya_alokasi": "Formula (estimasi; FIFO tanpa SPK)",
                        "status_sumber": "Estimasi formula dari BOM aktif; sumber FIFO tidak memiliki rincian SPK",
                    })
                for cost_no, component in sorted((formula_maps.get("formula_production_map") or {}).items()):
                    sale_production_rows.append({
                        **common, "no_spk": layer_spk, "reff_hpp_fifo": layer_ref or gp_ref,
                        "qty_layer_fifo": layer_qty if layer else None,
                        "hpp_satuan_fifo": layer_unit_cost if layer else None,
                        "cost_no": cost_no,
                        "deskripsi_biaya": component.get("description", ""),
                        "kategori": component.get("category", ""),
                        "formula_qty": float(component.get("qty") or 0) * ratio,
                        "qty_untuk_penjualan": float(component.get("qty") or 0) * ratio,
                        "biaya_per_unit_formula": component.get("unit_cost"),
                        "biaya_formula_per_spk": float(component.get("cost") or 0),
                        "biaya_formula_untuk_penjualan": float(component.get("cost") or 0) * ratio,
                        "biaya_produksi_untuk_penjualan": 0,
                        "hpp_terjual": 0,
                        "sumber_biaya_alokasi": "Formula (estimasi; FIFO tanpa SPK)",
                        "status_sumber": "Estimasi formula dari BOM aktif; sumber FIFO tidak memiliki rincian SPK",
                    })

            layer_amounts = []
            for layer in fifo_layers:
                layer_qty = abs(float(layer.get("qty") or 0))
                layer_amounts.append(round(layer_qty * float(layer.get("hpp_satuan") or 0), 2))
            if layer_amounts and source["hpp"] is not None:
                # Match the ledger HPP exactly, including any cent-level rounding
                # difference between FIFO detail rows and the outgoing ITEMHIST.
                layer_amounts[-1] = round(layer_amounts[-1] + float(source["hpp"]) - sum(layer_amounts), 2)

            jobs_by_spk = {}
            for job in matching_jobs:
                jobs_by_spk.setdefault(job["no_spk"], []).append(job)

            for layer_index, layer in enumerate(fifo_layers):
                layer_spk = str(layer.get("no_spk") or "").strip()
                layer_qty = abs(float(layer.get("qty") or 0))
                layer_hpp = layer_amounts[layer_index] if layer_index < len(layer_amounts) else 0.0
                layer_jobs = jobs_by_spk.get(layer_spk, [])
                layer_rows = []
                if not layer_jobs or layer_qty <= 0:
                    append_formula_estimate_rows(layer_qty, layer)
                    sale_production_rows.append({
                        **common, "no_spk": layer_spk, "reff_hpp_fifo": layer.get("ref_no", ""),
                        "qty_layer_fifo": layer_qty,
                        "hpp_satuan_fifo": float(layer.get("hpp_satuan") or 0),
                        "cost_no": "FIFO", "deskripsi_biaya": "Biaya FIFO Easy (rincian SPK tidak tersedia)",
                        "qty_untuk_penjualan": layer_qty,
                        "biaya_produksi_untuk_penjualan": 0,
                        "biaya_formula_untuk_penjualan": 0,
                        "hpp_terjual": layer_hpp,
                        "status_sumber": "HPP FIFO ditemukan, tetapi rincian biaya SPK untuk layer ini tidak tersedia",
                    })
                    continue

                planned_qty_by_spk = sum(float(job["qty_spk"] or 0) for job in layer_jobs)
                if planned_qty_by_spk <= 0:
                    planned_qty_by_spk = layer_qty
                for job in layer_jobs:
                    maps = maps_by_id.get(job["wodet_id"], {})
                    layer_ratio = layer_qty / planned_qty_by_spk if planned_qty_by_spk else 0
                    for material_no in sorted(set(maps.get("formula_map", {})) | set(maps.get("spk_map", {})) | set(maps.get("spm_map", {}))):
                        material = maps.get("formula_map", {}).get(material_no) or maps.get("spk_map", {}).get(material_no) or maps.get("spm_map", {}).get(material_no, {})
                        formula_material = maps.get("formula_map", {}).get(material_no, {})
                        spk_material = maps.get("spk_map", {}).get(material_no, {})
                        formula_material_cost = float(formula_material.get("cost") or 0) * job["qty_spk"] / float(maps.get("qty_build") or 1)
                        actual_material_weight = float(spk_material.get("cost") or 0) * layer_ratio if spk_material else 0.0
                        row = {
                            **common, "no_spk": layer_spk, "reff_hpp_fifo": layer.get("ref_no", ""),
                            "qty_layer_fifo": layer_qty,
                            "hpp_satuan_fifo": float(layer.get("hpp_satuan") or 0),
                            "material_no": material_no, "material_name": material.get("name", ""),
                            "formula_qty_per_spk": float(formula_material.get("qty") or 0) * job["qty_spk"] / float(maps.get("qty_build") or 1),
                            "qty_spk": spk_material.get("qty"),
                            "qty_material_untuk_penjualan": float(spk_material.get("qty") or 0) * layer_ratio,
                            "unit": material.get("unit", ""),
                            "formula_cost_per_spk": float(formula_material.get("cost") or 0) * job["qty_spk"] / float(maps.get("qty_build") or 1),
                            "spk_cost_per_spk": spk_material.get("cost"),
                            "biaya_material_untuk_penjualan": actual_material_weight,
                            "biaya_formula_untuk_penjualan": formula_material_cost * layer_ratio,
                            "hpp_terjual": 0,
                            "sumber_biaya_alokasi": "SPK aktual; HPP FIFO diproporsikan" if spk_material else "Formula (estimasi)",
                            "spm_cost_per_spk": float(maps.get("spm_map", {}).get(material_no, {}).get("cost") or 0) * layer_ratio,
                            "_hpp_weight": actual_material_weight,
                            "_hpp_component": "material",
                        }
                        if spk_material and actual_material_weight > 0:
                            layer_rows.append(row)
                        sale_material_rows.append(row)
                    for cost_no in sorted(set(maps.get("formula_production_map", {})) | set(maps.get("spk_production_map", {}))):
                        formula_cost = maps.get("formula_production_map", {}).get(cost_no, {})
                        spk_cost = maps.get("spk_production_map", {}).get(cost_no, {})
                        formula_production_cost = float(formula_cost.get("cost") or 0) * job["qty_spk"] / float(maps.get("qty_build") or 1)
                        actual_production_weight = float(spk_cost.get("cost") or 0) * layer_ratio if spk_cost else 0.0
                        row = {
                            **common, "no_spk": layer_spk, "reff_hpp_fifo": layer.get("ref_no", ""),
                            "qty_layer_fifo": layer_qty,
                            "hpp_satuan_fifo": float(layer.get("hpp_satuan") or 0),
                            "cost_no": cost_no,
                            "deskripsi_biaya": formula_cost.get("description") or spk_cost.get("description", ""),
                            "kategori": formula_cost.get("category") or spk_cost.get("category", ""),
                            "formula_qty": float(formula_cost.get("qty") or 0) * job["qty_spk"] / float(maps.get("qty_build") or 1),
                            "qty_spk": spk_cost.get("qty"),
                            "qty_untuk_penjualan": float(spk_cost.get("qty") or 0) * layer_ratio,
                            "biaya_per_unit_formula": formula_cost.get("unit_cost"),
                            "biaya_per_unit_spk": spk_cost.get("unit_cost"),
                            "biaya_formula_per_spk": formula_production_cost,
                            "biaya_spk_per_spk": spk_cost.get("cost"),
                            "biaya_produksi_untuk_penjualan": actual_production_weight,
                            "biaya_formula_untuk_penjualan": formula_production_cost * layer_ratio,
                            "hpp_terjual": 0,
                            "sumber_biaya_alokasi": "SPK aktual; HPP FIFO diproporsikan" if spk_cost else "Formula (estimasi)",
                            "_hpp_weight": actual_production_weight,
                            "_hpp_component": "production",
                        }
                        if spk_cost and actual_production_weight > 0:
                            layer_rows.append(row)
                        sale_production_rows.append(row)

                if layer_rows:
                    _allocate_profit_loss_export_total(layer_rows, layer_hpp, "_layer_hpp", "_hpp_weight")
                    for layer_row in layer_rows:
                        layer_row["hpp_terjual"] = layer_row.pop("_layer_hpp", 0)
                else:
                    sale_production_rows.append({
                        **common, "no_spk": layer_spk, "reff_hpp_fifo": layer.get("ref_no", ""),
                        "qty_layer_fifo": layer_qty,
                        "hpp_satuan_fifo": float(layer.get("hpp_satuan") or 0),
                        "cost_no": "FIFO", "deskripsi_biaya": "Biaya FIFO Easy (tanpa rincian biaya SPK)",
                        "qty_untuk_penjualan": layer_qty,
                        "biaya_produksi_untuk_penjualan": 0,
                        "biaya_formula_untuk_penjualan": 0,
                        "hpp_terjual": layer_hpp,
                        "status_sumber": "HPP FIFO ditemukan, tetapi rincian biaya SPK untuk layer ini tidak tersedia",
                    })

            if not fifo_layers:
                append_formula_estimate_rows(sold_qty)
                sale_production_rows.append({
                    **common, "cost_no": "FIFO",
                    "deskripsi_biaya": "Rincian layer FIFO tidak tersedia",
                    "biaya_produksi_untuk_penjualan": 0,
                    "biaya_formula_untuk_penjualan": 0,
                    "hpp_terjual": 0,
                    "status_sumber": "HPP ada pada Profit & Loss, tetapi jejak rinci ITEMHIST/FIFO tidak ditemukan",
                })

            # Keep actual SPM costs visible in the Material sheet even when
            # FIFO points to an adjustment or another layer without a source
            # SPK/material mapping. Do not spread this residual across BOM
            # components: show it as an explicit unallocated reconciliation row.
            spm_detail_total = sum(
                float(detail_row.get("spm_cost_per_spk") or 0)
                for detail_row in sale_material_rows
            )
            spm_unallocated = round(float(source.get("spm") or 0) - spm_detail_total, 2)
            if abs(spm_unallocated) >= 0.01:
                sale_material_rows.append({
                    **common,
                    "material_no": "SPM-UNALLOCATED",
                    "material_name": "Biaya SPM aktual belum terpetakan ke material/SPK",
                    "qty_material_untuk_penjualan": 0,
                    "spm_cost_per_spk": spm_unallocated,
                    "sumber_biaya_alokasi": "SPM aktual (rekonsiliasi; tanpa alokasi material)",
                    "status_sumber": "Nilai SPM tercatat pada Profit & Loss, tetapi FIFO tidak menyediakan SPK/material untuk mengalokasikannya",
                })

            formula_detail_rows = [
                detail_row
                for detail_row in sale_material_rows + sale_production_rows
                if detail_row.get("biaya_formula_untuk_penjualan") is not None
            ]
            if formula_detail_rows:
                formula_target = float(source.get("biaya_formula") or 0)
                formula_detail_total = sum(
                    float(detail_row.get("biaya_formula_untuk_penjualan") or 0)
                    for detail_row in formula_detail_rows
                )
                rounding_delta = round(formula_target - formula_detail_total, 2)
                if rounding_delta:
                    last_formula_row = formula_detail_rows[-1]
                    last_formula_row["biaya_formula_untuk_penjualan"] = round(
                        float(last_formula_row.get("biaya_formula_untuk_penjualan") or 0) + rounding_delta,
                        2,
                    )

            for detail_row in sale_material_rows + sale_production_rows:
                detail_row.pop("_hpp_weight", None)
                detail_row.pop("_hpp_component", None)
            if sale_material_rows:
                material_rows.extend(sale_material_rows)
            if sale_production_rows:
                production_rows.extend(sale_production_rows)
        return jsonify({"material_rows": material_rows, "production_rows": production_rows})
    except Exception as exc:
        app.logger.exception("Gagal mengambil rincian material/biaya produksi Profit & Loss")
        return jsonify({"message": "Gagal mengambil rincian material/biaya produksi Profit & Loss", "error": str(exc)}), 500
    finally:
        if con is not None:
            con.close()


@app.route("/api/profit-loss/remarks", methods=["POST"])
@jwt_required()
def api_profit_loss_remarks():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        payload = request.get_json(silent=True) or {}
        row_key = payload.get("row_key", "")
        remarks = payload.get("remarks", "")
        username = get_current_user().get("username", "")
        if not str(row_key or "").strip():
            return jsonify({"message": "row_key wajib diisi"}), 400
        _save_profit_loss_remark(row_key, remarks, username)
        log_activity(
            username=username,
            action="update",
            module="profit_loss",
            description="Update remarks Profit & Loss",
            metadata={"row_key": row_key},
        )
        return jsonify({"message": "Remarks berhasil disimpan"})
    except Exception as e:
        print(f"Error api_profit_loss_remarks: {e}")
        return jsonify({"message": "Gagal menyimpan remarks", "error": str(e)}), 500


ASSET_TABLE_HINTS = ("ASSET", "AKTIVA", "FIX", "FA")
BUILDING_ACCOUNT_NO_HINT = "6.00.00.015"
BUILDING_ACCOUNT_NAME_HINTS = ("PEMELIHARAAN", "PERBAIKAN", "BANGUNAN")
SALARY_EXPENSE_ACCOUNT_NO = "6.00.00.001"
SALARY_EXPENSE_ACCOUNT_NAME = "Gaji , Upah dan Tunjangan"
ETOLL_ACCOUNT_NO = "1.01.00.000"
ETOLL_ACCOUNT_NAME = "E-TOLL"
ETOLL_ACCOUNT_NOS = (
    "1.01.00.001",
    "1.01.00.002",
    "1.01.00.003",
    "1.01.00.004",
    "1.01.00.005",
)
TRANSPORT_EXPENSE_ACCOUNT_NO = "6.00.00.004"
TRANSPORT_EXPENSE_ACCOUNT_NAME = "BBM, Parkir, Tol & Transport"
UTILITY_EXPENSE_ACCOUNT_NO = "6.00.00.008"
UTILITY_EXPENSE_ACCOUNT_NAME = "Listrik, Telepon, Pulsa & Internet"
ASSET_COLUMN_CANDIDATES = {
    "no_aktiva": (
        "ASSETNO", "ASSETCODE", "ASSETNUMBER", "FIXASSETNO", "FIXASSETCODE",
        "FIXEDASSETNO", "FIXEDASSETCODE", "FACODE", "FANO", "FA_NO",
        "KODEAKTIVA", "NOAKTIVA", "CODE",
    ),
    "nama_aktiva": (
        "ASSETNAME", "ASSETDESCRIPTION", "FIXASSETNAME", "FIXEDASSETNAME",
        "FANAME", "FA_NAME", "NAMAAKTIVA", "NAME", "DESCRIPTION",
    ),
    "tanggal_aktiva": (
        "USEDATE", "USAGEDATE", "STARTDATE", "PURCHASEDATE", "ACQUISITIONDATE",
        "ACQDATE", "ACQUIREDATE", "TGLPENGGUNAAN", "TGLAKUISISI", "TRANSDATE",
    ),
    "nilai_aktiva": (
        "ASSETVALUE", "ASSETCOST", "ACQUISITIONCOST", "ACQUISITIONVALUE",
        "PURCHASEVALUE", "PURCHASEPRICE", "ORIGINALCOST", "NILAIAKTIVA",
        "VALUE", "COST", "AMOUNT",
    ),
    "deskripsi": ("NOTES", "NOTE", "DESCRIPTION", "MEMO", "REMARK"),
}

ACCOUNT_TABLE_HINTS = ("ACCOUNT", "AKUN", "GLACC", "GLACCOUNT", "CHART")
ACCOUNT_COLUMN_CANDIDATES = {
    "id": ("ACCOUNTID", "GLACCOUNTID", "GLACCID", "ACCID", "ID"),
    "no": ("GLACCOUNT", "ACCOUNTNO", "GLACCOUNTNO", "GLACCNO", "ACCNO", "NOAKUN", "KODEAKUN", "CODE"),
    "name": ("ACCOUNTNAME", "GLACCOUNTNAME", "GLACCNAME", "ACCNAME", "NAMAAKUN", "NAME", "DESCRIPTION"),
}
BUILDING_LEDGER_COLUMN_CANDIDATES = {
    "tanggal": ("TRANSDATE", "JOURNALDATE", "JV_DATE", "JVDATE", "GLDATE", "DATE", "TANGGAL"),
    "nilai": ("AMOUNT", "LOCALAMOUNT", "BASEAMOUNT", "PRIMEAMOUNT", "GLAMOUNT", "VALUE", "NILAI", "DEBIT", "CREDIT"),
    "debit": ("DEBIT", "DEBITAMOUNT", "DEBITVALUE"),
    "credit": ("CREDIT", "CREDITAMOUNT", "CREDITVALUE"),
    "account": ("ACCOUNTNO", "GLACCOUNTNO", "GLACCNO", "ACCNO", "NOAKUN", "KODEAKUN", "ACCOUNT", "GLACCOUNT"),
    "account_id": ("ACCOUNTID", "GLACCOUNTID", "GLACCID", "ACCID"),
    "account_name": ("ACCOUNTNAME", "GLACCOUNTNAME", "GLACCNAME", "ACCNAME", "NAMAAKUN"),
    "project": ("PROJECTNO", "PROJECTCODE", "PROJECTID", "PROJECT", "PROJNO", "JOBNO", "NO_PROJECT", "NOPROJECT"),
    "project_name": ("PROJECTNAME", "PROJNAME", "JOBNAME", "NAMA_PROJECT", "NAMAPROJECT"),
    "doc": ("TRANSACTIONNO", "JOURNALNO", "JVNUMBER", "JVNO", "GLNO", "REFNO", "VOUCHERNO", "FORMNO", "NOFORM", "INVOICENO", "DOCNO"),
    "desc": ("TRANSDESCRIPTION", "DESCRIPTION", "MEMO", "NOTES", "NOTE", "REMARK", "DESKRIPSI"),
}


def _identifier(name):
    clean = "".join(ch for ch in str(name or "").strip() if ch.isalnum() or ch == "_")
    if not clean:
        raise ValueError("Identifier kosong")
    return clean


def _get_table_columns(cur, table_name):
    cur.execute("""
        SELECT TRIM(rf.RDB$FIELD_NAME)
        FROM RDB$RELATION_FIELDS rf
        WHERE TRIM(rf.RDB$RELATION_NAME) = ?
        ORDER BY rf.RDB$FIELD_POSITION
    """, [table_name])
    return [str(row[0] or "").strip().upper() for row in cur.fetchall()]


def _get_user_tables(cur):
    cur.execute("""
        SELECT TRIM(RDB$RELATION_NAME)
        FROM RDB$RELATIONS
        WHERE COALESCE(RDB$SYSTEM_FLAG, 0) = 0
        ORDER BY RDB$RELATION_NAME
    """)
    return [str(row[0] or "").strip().upper() for row in cur.fetchall()]


def _table_exists(cur, table_name):
    return table_name.upper() in set(_get_user_tables(cur))


def _table_has_columns(cur, table_name, required_columns):
    columns = set(_get_table_columns(cur, table_name))
    return all(column.upper() in columns for column in required_columns)


def _match_column(columns, names):
    column_set = set(columns)
    return next((name for name in names if name in column_set), None)


def _text_expr(column):
    return f"CAST({_identifier(column)} AS VARCHAR(255))"


def _to_float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _extract_easy_doc_no(description, source="", trans_type="", row_id=""):
    text = str(description or "").strip()
    if ":" in text:
        candidate = text.rsplit(":", 1)[-1].strip()
        if candidate:
            return candidate
    parts = [str(source or "").strip(), str(trans_type or "").strip(), str(row_id or "").strip()]
    return "-".join(part for part in parts if part)


def _extract_salary_doc_no(description, source="", trans_type="", row_id=""):
    text = str(description or "").strip()
    upper_text = text.upper()
    marker = " NO "
    if marker in upper_text:
        start = upper_text.find(marker) + len(marker)
        end = upper_text.find(" PERIODE", start)
        candidate = text[start:end if end > start else None].strip()
        if candidate:
            return candidate
    parts = [str(source or "").strip(), str(trans_type or "").strip(), str(row_id or "").strip()]
    return "-".join(part for part in parts if part)


def _find_asset_table(cur):
    tables = _get_user_tables(cur)
    candidates = [table for table in tables if any(hint in table for hint in ASSET_TABLE_HINTS)]
    candidates += [table for table in tables if table not in candidates]
    best = None

    for table in candidates:
        columns = _get_table_columns(cur, table)
        mapping = {}
        score = 0
        for field, names in ASSET_COLUMN_CANDIDATES.items():
            match = _match_column(columns, names)
            if match:
                mapping[field] = match
                score += 1
        if any(hint in table for hint in ASSET_TABLE_HINTS):
            score += 2
        if {"no_aktiva", "nama_aktiva", "nilai_aktiva"}.issubset(mapping) and mapping.get("tanggal_aktiva"):
            best = (table, mapping, score)
            break
        if not best or score > best[2]:
            best = (table, mapping, score)

    if not best or not {"no_aktiva", "nama_aktiva", "nilai_aktiva"}.issubset(best[1]):
        return None, {}, []
    return best[0], best[1], _get_table_columns(cur, best[0])


def _build_aset_rows(cur, search="", date_from="", date_to="", offset=0, limit=50):
    table, mapping, columns = _find_asset_table(cur)
    if not table:
        return [], 0, {"message": "Tabel aktiva tetap belum ditemukan otomatis di database Easy."}

    table_sql = _identifier(table)
    select_exprs = [
        mapping.get("no_aktiva"),
        mapping.get("nama_aktiva"),
        mapping.get("tanggal_aktiva"),
        mapping.get("nilai_aktiva"),
        mapping.get("deskripsi"),
    ]
    select_sql = ", ".join(
        _identifier(col) if col else "NULL"
        for col in select_exprs
    )
    conditions = []
    params = []

    if search:
        search_conditions = []
        for col in (mapping.get("no_aktiva"), mapping.get("nama_aktiva"), mapping.get("deskripsi")):
            if col:
                search_conditions.append(f"LOWER({_identifier(col)}) CONTAINING LOWER(?)")
                params.append(search)
        if search_conditions:
            conditions.append("(" + " OR ".join(search_conditions) + ")")

    date_col = mapping.get("tanggal_aktiva")
    if date_col and date_from:
        conditions.append(f"{_identifier(date_col)} >= ?")
        params.append(date_from)
    if date_col and date_to:
        conditions.append(f"{_identifier(date_col)} <= ?")
        params.append(date_to)

    for disposed_col in ("DISPOSED", "DISPOSAL", "ISDISPOSED", "SOLD"):
        if disposed_col in columns:
            conditions.append(f"COALESCE({_identifier(disposed_col)}, 0) = 0")
            break

    where_sql = " WHERE " + " AND ".join(conditions) if conditions else ""
    order_col = mapping.get("tanggal_aktiva") or mapping.get("no_aktiva")

    count_sql = f"SELECT COUNT(*) FROM {table_sql}{where_sql}"
    cur.execute(count_sql, params)
    total = int(cur.fetchone()[0] or 0)

    sql = f"""
        SELECT FIRST ? SKIP ? {select_sql}
        FROM {table_sql}
        {where_sql}
        ORDER BY {_identifier(order_col)} DESC
    """
    cur.execute(sql, [limit, offset] + params)
    rows = cur.fetchall()

    data = []
    for row in rows:
        data.append({
            "no_aktiva": str(row[0] or "").strip(),
            "nama_aktiva": str(row[1] or "").strip(),
            "tanggal_aktiva": str(row[2]) if row[2] else "",
            "nilai_aktiva": float(row[3] or 0),
            "deskripsi": str(row[4] or "").strip(),
        })
    return data, total, {"table": table, "mapping": mapping}


def _find_account_table(cur):
    tables = _get_user_tables(cur)
    candidates = [table for table in tables if any(hint in table for hint in ACCOUNT_TABLE_HINTS)]
    candidates += [table for table in tables if table not in candidates]
    best = None

    for table in candidates:
        columns = _get_table_columns(cur, table)
        mapping = {}
        score = 0
        for field, names in ACCOUNT_COLUMN_CANDIDATES.items():
            match = _match_column(columns, names)
            if match:
                mapping[field] = match
                score += 1
        if any(hint in table for hint in ACCOUNT_TABLE_HINTS):
            score += 2
        if {"no", "name"}.issubset(mapping):
            return table, mapping
        if not best or score > best[2]:
            best = (table, mapping, score)

    if best and {"no", "name"}.issubset(best[1]):
        return best[0], best[1]
    return None, {}


def _find_building_account_refs(cur):
    table, mapping = _find_account_table(cur)
    refs = {"ids": [], "nos": [BUILDING_ACCOUNT_NO_HINT], "names": [], "table": table, "mapping": mapping}
    if not table:
        refs["message"] = "Tabel akun belum ditemukan otomatis."
        return refs

    table_sql = _identifier(table)
    no_col = mapping.get("no")
    name_col = mapping.get("name")
    id_col = mapping.get("id")
    select_cols = [
        _identifier(id_col) if id_col else "NULL",
        _identifier(no_col),
        _identifier(name_col),
    ]
    params = [BUILDING_ACCOUNT_NO_HINT]
    conditions = [f"{_text_expr(no_col)} = ?"]
    for hint in BUILDING_ACCOUNT_NAME_HINTS:
        conditions.append(f"UPPER({_text_expr(name_col)}) CONTAINING ?")
        params.append(hint)

    cur.execute(f"""
        SELECT {", ".join(select_cols)}
        FROM {table_sql}
        WHERE {" AND ".join(conditions)}
    """, params)
    for row in cur.fetchall():
        if row[0] is not None:
            refs["ids"].append(str(row[0]).strip())
        if row[1] is not None:
            refs["nos"].append(str(row[1]).strip())
        if row[2] is not None:
            refs["names"].append(str(row[2]).strip())

    refs["ids"] = list(dict.fromkeys(refs["ids"]))
    refs["nos"] = list(dict.fromkeys(refs["nos"]))
    refs["names"] = list(dict.fromkeys(refs["names"]))
    return refs


def _find_building_ledger_source(cur, account_refs):
    tables = _get_user_tables(cur)
    ignored = set(["ITEM", "PERSONDATA"])
    if account_refs.get("table"):
        ignored.add(account_refs["table"])
    candidates = [table for table in tables if table not in ignored]
    best = None

    for table in candidates:
        columns = _get_table_columns(cur, table)
        mapping = {}
        for field, names in BUILDING_LEDGER_COLUMN_CANDIDATES.items():
            match = _match_column(columns, names)
            if match:
                mapping[field] = match

        has_account = mapping.get("account") or mapping.get("account_id") or mapping.get("account_name")
        has_amount = mapping.get("nilai") or mapping.get("debit") or mapping.get("credit")
        if not has_account or not has_amount:
            continue

        matched_rows = 0
        try:
            account_condition, account_params = _building_account_condition(mapping, account_refs)
            cur.execute(f"SELECT COUNT(*) FROM {_identifier(table)} WHERE {account_condition}", account_params)
            matched_rows = int(cur.fetchone()[0] or 0)
        except Exception:
            matched_rows = 0

        score = 0
        score += 20 if matched_rows > 0 else 0
        score += 4 if mapping.get("tanggal") else 0
        score += 3 if mapping.get("project") else 0
        score += 2 if mapping.get("doc") else 0
        score += 1 if mapping.get("desc") else 0
        if any(hint in table for hint in ("GL", "JOURNAL", "JV", "LEDGER", "TRANS")):
            score += 3
        if score > (best[2] if best else -1):
            best = (table, mapping, score, matched_rows)

    if not best:
        return None, {}
    return best[0], {**best[1], "_matched_rows": best[3]}


def _get_building_ledger_candidates(cur, account_refs, limit=12):
    tables = _get_user_tables(cur)
    rows = []
    for table in tables:
        columns = _get_table_columns(cur, table)
        mapping = {}
        for field, names in BUILDING_LEDGER_COLUMN_CANDIDATES.items():
            match = _match_column(columns, names)
            if match:
                mapping[field] = match

        has_account = mapping.get("account") or mapping.get("account_id") or mapping.get("account_name")
        has_amount = mapping.get("nilai") or mapping.get("debit") or mapping.get("credit")
        if not has_account or not has_amount:
            continue

        matched_rows = 0
        try:
            account_condition, account_params = _building_account_condition(mapping, account_refs)
            cur.execute(f"SELECT COUNT(*) FROM {_identifier(table)} WHERE {account_condition}", account_params)
            matched_rows = int(cur.fetchone()[0] or 0)
        except Exception as exc:
            rows.append({"table": table, "mapping": mapping, "matched_rows": 0, "error": str(exc)})
            continue

        score = matched_rows
        if any(hint in table for hint in ("GL", "JOURNAL", "JV", "LEDGER", "TRANS")):
            score += 1000
        rows.append({"table": table, "mapping": mapping, "matched_rows": matched_rows, "score": score})

    rows.sort(key=lambda row: (row.get("matched_rows", 0), row.get("score", 0)), reverse=True)
    return rows[:limit]


def _building_account_condition(mapping, account_refs):
    conditions = []
    params = []
    if mapping.get("account") and account_refs.get("nos"):
        placeholders = ", ".join("?" for _ in account_refs["nos"])
        conditions.append(f"{_text_expr(mapping['account'])} IN ({placeholders})")
        params.extend(account_refs["nos"])
    if mapping.get("account_id") and account_refs.get("ids"):
        placeholders = ", ".join("?" for _ in account_refs["ids"])
        conditions.append(f"{_text_expr(mapping['account_id'])} IN ({placeholders})")
        params.extend(account_refs["ids"])
    if mapping.get("account_name"):
        name_conditions = []
        for hint in BUILDING_ACCOUNT_NAME_HINTS:
            name_conditions.append(f"UPPER({_text_expr(mapping['account_name'])}) CONTAINING ?")
            params.append(hint)
        conditions.append("(" + " AND ".join(name_conditions) + ")")
    if not conditions and mapping.get("account"):
        conditions.append(f"{_text_expr(mapping['account'])} = ?")
        params.append(BUILDING_ACCOUNT_NO_HINT)
    if not conditions:
        return "1 = 0", []
    return "(" + " OR ".join(conditions) + ")", params


def _build_bangunan_rows_easy_glhist(cur, search="", date_from="", date_to="", offset=0, limit=50):
    required = ("GLHISTID", "GLACCOUNT", "TRANSDATE", "BASEAMOUNT", "PROJECTID", "TRANSDESCRIPTION")
    if not _table_exists(cur, "GLHIST") or not _table_has_columns(cur, "GLHIST", required):
        return None

    has_project = _table_exists(cur, "PROJECT") and _table_has_columns(
        cur, "PROJECT", ("PROJECTID", "PROJECTNO", "PROJECTNAME")
    )
    has_account = _table_exists(cur, "GLACCNT") and _table_has_columns(
        cur, "GLACCNT", ("GLACCOUNT", "ACCOUNTNAME")
    )

    joins = []
    if has_project:
        joins.append("LEFT JOIN PROJECT p ON p.PROJECTID = gh.PROJECTID")
    if has_account:
        joins.append("LEFT JOIN GLACCNT ga ON ga.GLACCOUNT = gh.GLACCOUNT")

    conditions = ["CAST(gh.GLACCOUNT AS VARCHAR(255)) = ?"]
    params = [BUILDING_ACCOUNT_NO_HINT]

    if date_from:
        conditions.append("gh.TRANSDATE >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("gh.TRANSDATE <= ?")
        params.append(date_to)
    if search:
        search_conditions = [
            "LOWER(CAST(gh.TRANSDESCRIPTION AS VARCHAR(255))) CONTAINING LOWER(?)",
            "LOWER(CAST(gh.GLACCOUNT AS VARCHAR(255))) CONTAINING LOWER(?)",
        ]
        params.extend([search, search])
        if has_project:
            search_conditions.extend([
                "LOWER(CAST(p.PROJECTNO AS VARCHAR(255))) CONTAINING LOWER(?)",
                "LOWER(CAST(p.PROJECTNAME AS VARCHAR(255))) CONTAINING LOWER(?)",
            ])
            params.extend([search, search])
        conditions.append("(" + " OR ".join(search_conditions) + ")")

    join_sql = "\n        ".join(joins)
    where_sql = " WHERE " + " AND ".join(conditions)

    cur.execute(f"""
        SELECT COUNT(*)
        FROM GLHIST gh
        {join_sql}
        {where_sql}
    """, params)
    total = int(cur.fetchone()[0] or 0)

    summary = {"nilai": 0, "total_project": 0}
    project_count_expr = (
        "COUNT(DISTINCT CASE WHEN p.PROJECTNO IS NOT NULL AND p.PROJECTNO <> '0' THEN p.PROJECTNO END)"
        if has_project else "0"
    )
    cur.execute(f"""
        SELECT
            COALESCE(SUM(ABS(gh.BASEAMOUNT)), 0),
            {project_count_expr}
        FROM GLHIST gh
        {join_sql}
        {where_sql}
    """, params)
    summary_row = cur.fetchone()
    if summary_row:
        summary = {
            "nilai": round(_to_float(summary_row[0]), 2),
            "total_project": int(summary_row[1] or 0),
        }

    project_no_expr = "p.PROJECTNO" if has_project else "NULL"
    project_name_expr = "p.PROJECTNAME" if has_project else "NULL"
    account_name_expr = "ga.ACCOUNTNAME" if has_account else "NULL"
    source_expr = "gh.SOURCE" if "SOURCE" in _get_table_columns(cur, "GLHIST") else "NULL"
    trans_type_expr = "gh.TRANSTYPE" if "TRANSTYPE" in _get_table_columns(cur, "GLHIST") else "NULL"

    cur.execute(f"""
        SELECT FIRST ? SKIP ?
            gh.TRANSDATE,
            {project_no_expr},
            {project_name_expr},
            gh.GLACCOUNT,
            {account_name_expr},
            gh.TRANSDESCRIPTION,
            gh.BASEAMOUNT,
            {source_expr},
            {trans_type_expr},
            gh.GLHISTID
        FROM GLHIST gh
        {join_sql}
        {where_sql}
        ORDER BY gh.TRANSDATE DESC, gh.GLHISTID DESC
    """, [limit, offset] + params)

    rows = cur.fetchall()
    data = []
    for row in rows:
        no_project = str(row[1] or "").strip()
        nama_project = str(row[2] or "").strip()
        if no_project == "0" and nama_project.upper() == "NON PROJECT":
            no_project = ""
        data.append({
            "tanggal": str(row[0]) if row[0] else "",
            "no_project": no_project,
            "nama_project": nama_project,
            "no_akun": str(row[3] or BUILDING_ACCOUNT_NO_HINT).strip(),
            "nama_akun": str(row[4] or "Pemeliharaan dan Perbaikan Bangunan").strip(),
            "no_dokumen": _extract_easy_doc_no(row[5], row[7], row[8], row[9]),
            "deskripsi": str(row[5] or "").strip(),
            "nilai": round(abs(_to_float(row[6])), 2),
        })

    meta = {
        "table": "GLHIST",
        "mapping": {
            "tanggal": "TRANSDATE",
            "nilai": "BASEAMOUNT",
            "account": "GLACCOUNT",
            "project": "PROJECT.PROJECTNO" if has_project else "PROJECTID",
            "project_name": "PROJECT.PROJECTNAME" if has_project else None,
            "account_name": "GLACCNT.ACCOUNTNAME" if has_account else None,
            "doc": "TRANSDESCRIPTION",
            "desc": "TRANSDESCRIPTION",
        },
        "matched_rows": total,
        "account": {"nos": [BUILDING_ACCOUNT_NO_HINT], "table": "GLACCNT" if has_account else None},
        "summary": summary,
    }
    return data, total, meta


def _build_bangunan_rows(cur, search="", date_from="", date_to="", offset=0, limit=50):
    easy_glhist_rows = _build_bangunan_rows_easy_glhist(cur, search, date_from, date_to, offset, limit)
    if easy_glhist_rows is not None:
        return easy_glhist_rows

    account_refs = _find_building_account_refs(cur)
    table, mapping = _find_building_ledger_source(cur, account_refs)
    if not table:
        return [], 0, {
            "message": "Sumber transaksi bangunan belum ditemukan otomatis. Perlu cek nama tabel jurnal/project di database Easy.",
            "account": account_refs,
        }

    table_sql = _identifier(table)
    account_condition, params = _building_account_condition(mapping, account_refs)
    conditions = [account_condition]

    date_col = mapping.get("tanggal")
    if date_col and date_from:
        conditions.append(f"{_identifier(date_col)} >= ?")
        params.append(date_from)
    if date_col and date_to:
        conditions.append(f"{_identifier(date_col)} <= ?")
        params.append(date_to)
    if search:
        search_conditions = []
        for col in (mapping.get("project"), mapping.get("project_name"), mapping.get("doc"), mapping.get("desc")):
            if col:
                search_conditions.append(f"LOWER({_text_expr(col)}) CONTAINING LOWER(?)")
                params.append(search)
        if search_conditions:
            conditions.append("(" + " OR ".join(search_conditions) + ")")

    amount_expr = "0"
    if mapping.get("nilai"):
        amount_expr = f"COALESCE({_identifier(mapping['nilai'])}, 0)"
    elif mapping.get("debit") and mapping.get("credit"):
        amount_expr = f"COALESCE({_identifier(mapping['debit'])}, 0) - COALESCE({_identifier(mapping['credit'])}, 0)"
    elif mapping.get("debit"):
        amount_expr = f"COALESCE({_identifier(mapping['debit'])}, 0)"
    elif mapping.get("credit"):
        amount_expr = f"COALESCE({_identifier(mapping['credit'])}, 0)"

    select_exprs = [
        _identifier(date_col) if date_col else "NULL",
        _identifier(mapping.get("project")) if mapping.get("project") else "NULL",
        _identifier(mapping.get("project_name")) if mapping.get("project_name") else "NULL",
        _identifier(mapping.get("account")) if mapping.get("account") else "NULL",
        _identifier(mapping.get("account_name")) if mapping.get("account_name") else "NULL",
        _identifier(mapping.get("doc")) if mapping.get("doc") else "NULL",
        _identifier(mapping.get("desc")) if mapping.get("desc") else "NULL",
        amount_expr,
    ]
    where_sql = " WHERE " + " AND ".join(conditions)
    order_col = date_col or mapping.get("doc") or mapping.get("project") or mapping.get("account")

    count_sql = f"SELECT COUNT(*) FROM {table_sql}{where_sql}"
    cur.execute(count_sql, params)
    total = int(cur.fetchone()[0] or 0)

    sql = f"""
        SELECT FIRST ? SKIP ? {", ".join(select_exprs)}
        FROM {table_sql}
        {where_sql}
        ORDER BY {_identifier(order_col)} DESC
    """
    cur.execute(sql, [limit, offset] + params)
    rows = cur.fetchall()

    fallback_no = account_refs.get("nos", [BUILDING_ACCOUNT_NO_HINT])[0] if account_refs.get("nos") else BUILDING_ACCOUNT_NO_HINT
    fallback_name = account_refs.get("names", ["Pemeliharaan dan Perbaikan Bangunan"])[0] if account_refs.get("names") else "Pemeliharaan dan Perbaikan Bangunan"
    data = []
    for row in rows:
        data.append({
            "tanggal": str(row[0]) if row[0] else "",
            "no_project": str(row[1] or "").strip(),
            "nama_project": str(row[2] or "").strip(),
            "no_akun": str(row[3] or fallback_no).strip(),
            "nama_akun": str(row[4] or fallback_name).strip(),
            "no_dokumen": str(row[5] or "").strip(),
            "deskripsi": str(row[6] or "").strip(),
            "nilai": round(abs(_to_float(row[7])), 2),
        })
    matched_rows = mapping.pop("_matched_rows", 0)
    return data, total, {"table": table, "mapping": mapping, "matched_rows": matched_rows, "account": account_refs}


def _build_beban_account_rows(
    cur,
    account_no,
    account_name,
    search="",
    date_from="",
    date_to="",
    offset=0,
    limit=50,
    doc_extractor=_extract_easy_doc_no,
):
    account_nos = list(account_no) if isinstance(account_no, (list, tuple, set)) else [account_no]
    required = ("GLHISTID", "GLACCOUNT", "TRANSDATE", "BASEAMOUNT", "TRANSDESCRIPTION")
    if not _table_exists(cur, "GLHIST") or not _table_has_columns(cur, "GLHIST", required):
        return [], 0, {"message": "Sumber GLHIST untuk beban belum ditemukan di database Easy."}

    has_account = _table_exists(cur, "GLACCNT") and _table_has_columns(
        cur, "GLACCNT", ("GLACCOUNT", "ACCOUNTNAME")
    )
    glhist_columns = set(_get_table_columns(cur, "GLHIST"))
    joins = ["LEFT JOIN GLACCNT ga ON ga.GLACCOUNT = gh.GLACCOUNT"] if has_account else []
    join_sql = "\n        ".join(joins)

    placeholders = ", ".join("?" for _ in account_nos)
    conditions = [f"CAST(gh.GLACCOUNT AS VARCHAR(255)) IN ({placeholders})"]
    params = account_nos[:]

    if date_from:
        conditions.append("gh.TRANSDATE >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("gh.TRANSDATE <= ?")
        params.append(date_to)
    if search:
        search_conditions = [
            "LOWER(CAST(gh.TRANSDESCRIPTION AS VARCHAR(255))) CONTAINING LOWER(?)",
            "LOWER(CAST(gh.GLACCOUNT AS VARCHAR(255))) CONTAINING LOWER(?)",
        ]
        params.extend([search, search])
        if has_account:
            search_conditions.append("LOWER(CAST(ga.ACCOUNTNAME AS VARCHAR(255))) CONTAINING LOWER(?)")
            params.append(search)
        conditions.append("(" + " OR ".join(search_conditions) + ")")

    where_sql = " WHERE " + " AND ".join(conditions)
    source_expr = "gh.SOURCE" if "SOURCE" in glhist_columns else "NULL"
    trans_type_expr = "gh.TRANSTYPE" if "TRANSTYPE" in glhist_columns else "NULL"
    account_name_expr = "ga.ACCOUNTNAME" if has_account else "NULL"

    cur.execute(f"""
        SELECT COUNT(*), COALESCE(SUM(ABS(gh.BASEAMOUNT)), 0)
        FROM GLHIST gh
        {join_sql}
        {where_sql}
    """, params)
    count_row = cur.fetchone()
    total = int(count_row[0] or 0)
    total_nilai = round(_to_float(count_row[1]), 2)

    cur.execute(f"""
        SELECT FIRST ? SKIP ?
            gh.TRANSDATE,
            gh.GLACCOUNT,
            {account_name_expr},
            {source_expr},
            {trans_type_expr},
            gh.TRANSDESCRIPTION,
            gh.BASEAMOUNT,
            gh.GLHISTID
        FROM GLHIST gh
        {join_sql}
        {where_sql}
        ORDER BY gh.TRANSDATE DESC, gh.GLHISTID DESC
    """, [limit, offset] + params)

    data = []
    for row in cur.fetchall():
        data.append({
            "tanggal": str(row[0]) if row[0] else "",
            "no_akun": str(row[1] or account_nos[0]).strip(),
            "nama_akun": str(row[2] or account_name).strip(),
            "sumber": str(row[3] or "").strip(),
            "tipe_transaksi": str(row[4] or "").strip(),
            "no_dokumen": doc_extractor(row[5], row[3], row[4], row[7]),
            "deskripsi": str(row[5] or "").strip(),
            "nilai": round(abs(_to_float(row[6])), 2),
        })

    return data, total, {
        "table": "GLHIST",
        "mapping": {
            "tanggal": "TRANSDATE",
            "account": "GLACCOUNT",
            "account_name": "GLACCNT.ACCOUNTNAME" if has_account else None,
            "source": "SOURCE" if "SOURCE" in glhist_columns else None,
            "trans_type": "TRANSTYPE" if "TRANSTYPE" in glhist_columns else None,
            "doc": "TRANSDESCRIPTION",
            "desc": "TRANSDESCRIPTION",
            "nilai": "BASEAMOUNT",
        },
        "matched_rows": total,
        "account": {"nos": account_nos, "name": account_name},
        "summary": {"total_transaksi": total, "nilai": total_nilai},
    }


def _build_beban_gaji_rows(cur, search="", date_from="", date_to="", offset=0, limit=50):
    return _build_beban_account_rows(
        cur,
        SALARY_EXPENSE_ACCOUNT_NO,
        SALARY_EXPENSE_ACCOUNT_NAME,
        search,
        date_from,
        date_to,
        offset,
        limit,
        _extract_salary_doc_no,
    )


def _build_beban_etoll_rows(cur, search="", date_from="", date_to="", offset=0, limit=50):
    data, total, meta = _build_beban_account_rows(
        cur,
        ETOLL_ACCOUNT_NOS,
        ETOLL_ACCOUNT_NAME,
        search,
        date_from,
        date_to,
        offset,
        limit,
        _extract_easy_doc_no,
    )
    if total > 0:
        return data, total, meta

    return _build_beban_etoll_jvdet_rows(cur, search, date_from, date_to, offset, limit)


def _build_beban_etoll_jvdet_rows(cur, search="", date_from="", date_to="", offset=0, limit=50):
    account_nos = list(ETOLL_ACCOUNT_NOS)
    if not _table_exists(cur, "JVDET") or not _table_exists(cur, "JV"):
        return [], 0, {"message": "Transaksi E-TOLL belum ditemukan di GLHIST/JVDET Easy."}
    if not _table_has_columns(cur, "JVDET", ("JVID", "GLACCOUNT", "GLAMOUNT")):
        return [], 0, {"message": "Kolom JVDET untuk E-TOLL belum sesuai."}
    if not _table_has_columns(cur, "JV", ("JVID", "TRANSDATE", "JVNUMBER", "TRANSDESCRIPTION")):
        return [], 0, {"message": "Kolom JV untuk E-TOLL belum sesuai."}

    has_account = _table_exists(cur, "GLACCNT") and _table_has_columns(
        cur, "GLACCNT", ("GLACCOUNT", "ACCOUNTNAME")
    )
    jv_columns = set(_get_table_columns(cur, "JV"))
    jvdet_columns = set(_get_table_columns(cur, "JVDET"))
    joins = ["JOIN JV j ON j.JVID = d.JVID"]
    if has_account:
        joins.append("LEFT JOIN GLACCNT ga ON ga.GLACCOUNT = d.GLACCOUNT")
    join_sql = "\n        ".join(joins)

    placeholders = ", ".join("?" for _ in account_nos)
    conditions = [f"CAST(d.GLACCOUNT AS VARCHAR(255)) IN ({placeholders})"]
    params = account_nos[:]

    if date_from:
        conditions.append("j.TRANSDATE >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("j.TRANSDATE <= ?")
        params.append(date_to)
    if search:
        search_conditions = [
            "LOWER(CAST(j.JVNUMBER AS VARCHAR(255))) CONTAINING LOWER(?)",
            "LOWER(CAST(j.TRANSDESCRIPTION AS VARCHAR(255))) CONTAINING LOWER(?)",
            "LOWER(CAST(d.GLACCOUNT AS VARCHAR(255))) CONTAINING LOWER(?)",
        ]
        params.extend([search, search, search])
        if "DESCRIPTION" in jvdet_columns:
            search_conditions.append("LOWER(CAST(d.DESCRIPTION AS VARCHAR(255))) CONTAINING LOWER(?)")
            params.append(search)
        if has_account:
            search_conditions.append("LOWER(CAST(ga.ACCOUNTNAME AS VARCHAR(255))) CONTAINING LOWER(?)")
            params.append(search)
        conditions.append("(" + " OR ".join(search_conditions) + ")")

    where_sql = " WHERE " + " AND ".join(conditions)
    source_expr = "j.SOURCE" if "SOURCE" in jv_columns else "NULL"
    trans_type_expr = "j.TRANSTYPE" if "TRANSTYPE" in jv_columns else "NULL"
    detail_desc_expr = "d.DESCRIPTION" if "DESCRIPTION" in jvdet_columns else "NULL"
    account_name_expr = "ga.ACCOUNTNAME" if has_account else "NULL"

    cur.execute(f"""
        SELECT COUNT(*), COALESCE(SUM(ABS(d.GLAMOUNT)), 0)
        FROM JVDET d
        {join_sql}
        {where_sql}
    """, params)
    count_row = cur.fetchone()
    total = int(count_row[0] or 0)
    total_nilai = round(_to_float(count_row[1]), 2)

    cur.execute(f"""
        SELECT FIRST ? SKIP ?
            j.TRANSDATE,
            d.GLACCOUNT,
            {account_name_expr},
            {source_expr},
            {trans_type_expr},
            j.JVNUMBER,
            COALESCE({detail_desc_expr}, j.TRANSDESCRIPTION),
            d.GLAMOUNT
        FROM JVDET d
        {join_sql}
        {where_sql}
        ORDER BY j.TRANSDATE DESC, j.JVID DESC
    """, [limit, offset] + params)

    data = []
    for row in cur.fetchall():
        data.append({
            "tanggal": str(row[0]) if row[0] else "",
            "no_akun": str(row[1] or ETOLL_ACCOUNT_NO).strip(),
            "nama_akun": str(row[2] or ETOLL_ACCOUNT_NAME).strip(),
            "sumber": str(row[3] or "").strip(),
            "tipe_transaksi": str(row[4] or "").strip(),
            "no_dokumen": str(row[5] or "").strip(),
            "deskripsi": str(row[6] or "").strip(),
            "nilai": round(abs(_to_float(row[7])), 2),
        })

    return data, total, {
        "table": "JVDET",
        "mapping": {
            "tanggal": "JV.TRANSDATE",
            "account": "JVDET.GLACCOUNT",
            "account_name": "GLACCNT.ACCOUNTNAME" if has_account else None,
            "source": "JV.SOURCE" if "SOURCE" in jv_columns else None,
            "trans_type": "JV.TRANSTYPE" if "TRANSTYPE" in jv_columns else None,
            "doc": "JV.JVNUMBER",
            "desc": "JVDET.DESCRIPTION/JV.TRANSDESCRIPTION",
            "nilai": "JVDET.GLAMOUNT",
        },
        "matched_rows": total,
        "account": {"nos": account_nos, "name": ETOLL_ACCOUNT_NAME},
        "summary": {"total_transaksi": total, "nilai": total_nilai},
    }


def _build_beban_transport_rows(cur, search="", date_from="", date_to="", offset=0, limit=50):
    return _build_beban_account_rows(
        cur,
        TRANSPORT_EXPENSE_ACCOUNT_NO,
        TRANSPORT_EXPENSE_ACCOUNT_NAME,
        search,
        date_from,
        date_to,
        offset,
        limit,
        _extract_easy_doc_no,
    )


def _build_beban_utilitas_rows(cur, search="", date_from="", date_to="", offset=0, limit=50):
    return _build_beban_account_rows(
        cur,
        UTILITY_EXPENSE_ACCOUNT_NO,
        UTILITY_EXPENSE_ACCOUNT_NAME,
        search,
        date_from,
        date_to,
        offset,
        limit,
        _extract_easy_doc_no,
    )


@app.route("/api/aset")
@jwt_required()
def api_aset():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_aset_rows(cur, search, date_from, date_to, offset, limit)
        con.close()
        return jsonify({
            "data": filter_record_columns("aset", data),
            "total": total,
            "summary": {
                "total_aset": total,
                "nilai_aktiva": round(sum(row["nilai_aktiva"] for row in data), 2),
            },
            "meta": meta,
        })
    except Exception as e:
        print(f"Error api_aset: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)})


@app.route("/api/aset/export")
@jwt_required()
def api_aset_export():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_aset_rows(cur, search, date_from, date_to, 0, 99999)
        con.close()
        return jsonify({"data": filter_record_columns("aset", data), "total_rows": total, "meta": meta})
    except Exception as e:
        print(f"Error api_aset_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/aset/bangunan")
@jwt_required()
def api_aset_bangunan():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_bangunan_rows(cur, search, date_from, date_to, offset, limit)
        con.close()
        meta_summary = meta.get("summary", {}) if isinstance(meta, dict) else {}
        return jsonify({
            "data": filter_record_columns("aset_bangunan", data),
            "total": total,
            "summary": {
                "total_transaksi": total,
                "nilai": meta_summary.get("nilai", round(sum(row["nilai"] for row in data), 2)),
                "total_project": meta_summary.get(
                    "total_project",
                    len(set(row["no_project"] for row in data if row.get("no_project") and row.get("no_project") != "0")),
                ),
            },
            "meta": meta,
        })
    except Exception as e:
        print(f"Error api_aset_bangunan: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)})


@app.route("/api/aset/bangunan/export")
@jwt_required()
def api_aset_bangunan_export():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_bangunan_rows(cur, search, date_from, date_to, 0, 99999)
        con.close()
        return jsonify({"data": filter_record_columns("aset_bangunan", data), "total_rows": total, "meta": meta})
    except Exception as e:
        print(f"Error api_aset_bangunan_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/aset/bangunan/debug")
@jwt_required()
def api_aset_bangunan_debug():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        account_refs = _find_building_account_refs(cur)
        candidates = _get_building_ledger_candidates(cur, account_refs)
        table, mapping = _find_building_ledger_source(cur, account_refs)
        con.close()
        matched_rows = mapping.pop("_matched_rows", 0) if mapping else 0
        return jsonify({
            "account": account_refs,
            "selected": {"table": table, "mapping": mapping, "matched_rows": matched_rows},
            "candidates": candidates,
        })
    except Exception as e:
        print(f"Error api_aset_bangunan_debug: {e}")
        return jsonify({"error": str(e), "account": {}, "selected": {}, "candidates": []})


@app.route("/api/beban/gaji")
@jwt_required()
def api_beban_gaji():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_beban_gaji_rows(cur, search, date_from, date_to, offset, limit)
        con.close()
        meta_summary = meta.get("summary", {}) if isinstance(meta, dict) else {}
        return jsonify({
            "data": filter_record_columns("beban_gaji", data),
            "total": total,
            "summary": {
                "total_transaksi": meta_summary.get("total_transaksi", total),
                "nilai": meta_summary.get("nilai", round(sum(row["nilai"] for row in data), 2)),
            },
            "meta": meta,
        })
    except Exception as e:
        print(f"Error api_beban_gaji: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)})


@app.route("/api/beban/gaji/export")
@jwt_required()
def api_beban_gaji_export():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_beban_gaji_rows(cur, search, date_from, date_to, 0, 99999)
        con.close()
        return jsonify({"data": filter_record_columns("beban_gaji", data), "total_rows": total, "meta": meta})
    except Exception as e:
        print(f"Error api_beban_gaji_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/beban/etoll")
@jwt_required()
def api_beban_etoll():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_beban_etoll_rows(cur, search, date_from, date_to, offset, limit)
        con.close()
        meta_summary = meta.get("summary", {}) if isinstance(meta, dict) else {}
        return jsonify({
            "data": filter_record_columns("beban_etoll", data),
            "total": total,
            "summary": {
                "total_transaksi": meta_summary.get("total_transaksi", total),
                "nilai": meta_summary.get("nilai", round(sum(row["nilai"] for row in data), 2)),
            },
            "meta": meta,
        })
    except Exception as e:
        print(f"Error api_beban_etoll: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)})


@app.route("/api/beban/etoll/export")
@jwt_required()
def api_beban_etoll_export():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_beban_etoll_rows(cur, search, date_from, date_to, 0, 99999)
        con.close()
        return jsonify({"data": filter_record_columns("beban_etoll", data), "total_rows": total, "meta": meta})
    except Exception as e:
        print(f"Error api_beban_etoll_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/beban/transport")
@jwt_required()
def api_beban_transport():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_beban_transport_rows(cur, search, date_from, date_to, offset, limit)
        con.close()
        meta_summary = meta.get("summary", {}) if isinstance(meta, dict) else {}
        return jsonify({
            "data": filter_record_columns("beban_transport", data),
            "total": total,
            "summary": {
                "total_transaksi": meta_summary.get("total_transaksi", total),
                "nilai": meta_summary.get("nilai", round(sum(row["nilai"] for row in data), 2)),
            },
            "meta": meta,
        })
    except Exception as e:
        print(f"Error api_beban_transport: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)})


@app.route("/api/beban/transport/export")
@jwt_required()
def api_beban_transport_export():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_beban_transport_rows(cur, search, date_from, date_to, 0, 99999)
        con.close()
        return jsonify({"data": filter_record_columns("beban_transport", data), "total_rows": total, "meta": meta})
    except Exception as e:
        print(f"Error api_beban_transport_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/beban/utilitas")
@jwt_required()
def api_beban_utilitas():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_beban_utilitas_rows(cur, search, date_from, date_to, offset, limit)
        con.close()
        meta_summary = meta.get("summary", {}) if isinstance(meta, dict) else {}
        return jsonify({
            "data": filter_record_columns("beban_utilitas", data),
            "total": total,
            "summary": {
                "total_transaksi": meta_summary.get("total_transaksi", total),
                "nilai": meta_summary.get("nilai", round(sum(row["nilai"] for row in data), 2)),
            },
            "meta": meta,
        })
    except Exception as e:
        print(f"Error api_beban_utilitas: {e}")
        return jsonify({"data": [], "total": 0, "summary": {}, "error": str(e)})


@app.route("/api/beban/utilitas/export")
@jwt_required()
def api_beban_utilitas_export():
    if not check_permission("akuntansi"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        data, total, meta = _build_beban_utilitas_rows(cur, search, date_from, date_to, 0, 99999)
        con.close()
        return jsonify({"data": filter_record_columns("beban_utilitas", data), "total_rows": total, "meta": meta})
    except Exception as e:
        print(f"Error api_beban_utilitas_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


# FPB = Faktur dari penerimaan barang (invoice pembelian biasa, ISDP = 0)
# Beda dengan Faktur Uang Muka (ISDP = 1)
#
# Tabel:
#   APINV       → header faktur (No, Tgl, Nilai, Paid, Owing, Deskripsi)
#   PERSONDATA  → Nama & No Pemasok
#   TERMOPMT    → Term pembayaran untuk hitung Jatuh Tempo
#   APDPDET     → Detail uang muka yang dipakai (subquery)
#   APCHEQ      → Header faktur uang muka (subquery untuk No & Tgl DP)
#
# Field mapping:
#   Nilai Faktur   = APINV.INVOICEAMOUNT
#   Uang Muka      = APINV.DPUSED  (total DP yang sudah dipotong)
#   Nilai Terbayar = APINV.PAIDAMOUNT
#   Terhutang      = APINV.OWING
#   Jatuh Tempo    = INVOICEDATE + TERMOPMT.NETDAYS (jika tidak ada → INVOICEDATE + 30)
#
# Filter: APINV.ISDP = 0 (bukan faktur uang muka)
#         APINV.INVOICETYPE = 1 (faktur biasa, bukan credit note)

def _fpb_where_clause(search, date_from, date_to, status):
    # Filter utama: BILL=1 = faktur dari penerimaan barang (bukan uang muka)
    # ISDP=1 = faktur uang muka (kita exclude)
    conditions = ["ai.BILL = 1", "(ai.ISDP IS NULL OR ai.ISDP = 0)"]
    params = []

    if search:
        conditions.append("""(
            LOWER(ai.INVOICENO)          CONTAINING LOWER(?)
            OR LOWER(pd.NAME)            CONTAINING LOWER(?)
            OR LOWER(pd.PERSONNO)        CONTAINING LOWER(?)
            OR LOWER(ai.DESCRIPTION)     CONTAINING LOWER(?)
            OR LOWER(ai.PURCHASEORDERNO) CONTAINING LOWER(?)
        )""")
        params += [search, search, search, search, search]

    if date_from:
        conditions.append("ai.INVOICEDATE >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("ai.INVOICEDATE <= ?")
        params.append(date_to)

    if status == "lunas":
        conditions.append("ai.OWING <= 0")
    elif status == "belum_lunas":
        conditions.append("ai.OWING > 0")
    elif status == "jatuh_tempo":
        conditions.append("ai.OWING > 0 AND (ai.INVOICEDATE + 30) < CURRENT_DATE")

    return " AND ".join(conditions), params


def _build_fpb_rows(rows):
    from datetime import date, timedelta
    today = date.today()
    data  = []

    for row in rows:
        inv_amount  = float(row[5]  or 0)
        dp_used     = float(row[6]  or 0)
        paid_amount = float(row[7]  or 0)
        owing       = float(row[8]  or 0)
        net_days    = int(row[9]    or 30)
        inv_date    = row[3]

        # Hitung jatuh tempo
        if inv_date:
            due_date = inv_date + timedelta(days=net_days)
            due_str  = str(due_date)
            overdue  = owing > 0 and due_date < today
        else:
            due_str  = ""
            overdue  = False

        # Status
        if owing <= 0:
            status = "Lunas"
        elif overdue:
            status = "Jatuh Tempo"
        else:
            status = "Belum Lunas"

        # NOFORM = No formulir/referensi (bisa dipakai sebagai No Faktur UM)
        # SHIPDATE = tanggal faktur uang muka jika ada
        data.append({
            "no_faktur":         str(row[0]  or "").strip(),
            "no_faktur_dp":      str(row[1]  or "").strip(),   # NOFORM
            "tgl_faktur_dp":     str(row[2])  if row[2]  else "",  # SHIPDATE
            "tgl_faktur":        str(row[3])  if row[3]  else "",
            "no_pemasok":        str(row[10] or "").strip(),
            "nama_pemasok":      str(row[11] or "").strip(),
            "nilai_faktur":      inv_amount,
            "uang_muka":         dp_used,
            "nilai_terbayar":    paid_amount,
            "terhutang":         owing,
            "jatuh_tempo":       due_str,
            "deskripsi":         str(row[4]  or "").replace('\r\n', ' ').replace('\n', ' ').strip(),
            "no_po":             str(row[12] or "").strip(),
            "status":            status,
            "overdue":           overdue,
        })
    return data


_FPB_SELECT = """
    ai.INVOICENO,
    ai.NOFORM,
    ai.SHIPDATE,
    ai.INVOICEDATE,
    ai.DESCRIPTION,
    ai.INVOICEAMOUNT,
    ai.DPUSED,
    ai.PAIDAMOUNT,
    ai.OWING,
    COALESCE(tm.NETDAYS, 30),
    pd.PERSONNO,
    pd.NAME,
    ai.PURCHASEORDERNO
"""

_FPB_FROM = """
    FROM APINV ai
    LEFT JOIN PERSONDATA pd ON pd.ID       = ai.VENDORID
    LEFT JOIN TERMOPMT   tm ON tm.TERMID  = ai.TERMSID
"""


@app.route("/api/fpb")
@jwt_required()
def api_fpb():
    """Daftar FPB (Faktur Penerimaan Barang) dengan pagination."""
    if not check_permission("pembelian"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")
        offset    = int(request.args.get("offset", 0))
        limit     = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        where_sql, params_where = _fpb_where_clause(search, date_from, date_to, status)

        sql = f"""
            SELECT FIRST ? SKIP ?
                {_FPB_SELECT}
            {_FPB_FROM}
            WHERE {where_sql}
            ORDER BY ai.INVOICEDATE DESC, ai.INVOICENO
        """
        cur.execute(sql, [limit, offset] + params_where)
        rows = cur.fetchall()

        # Count total + summary finansial
        sql_count = f"""
            SELECT
                COUNT(*),
                SUM(ai.INVOICEAMOUNT),
                SUM(ai.PAIDAMOUNT),
                SUM(ai.OWING)
            {_FPB_FROM}
            WHERE {where_sql}
        """
        cur.execute(sql_count, params_where)
        agg = cur.fetchone()
        con.close()

        data = _build_fpb_rows(rows)

        return jsonify({
            "data":          filter_record_columns("fpb", data),
            "total_rows":    len(data),
            "total_faktur":  int(agg[0]   or 0),
            "total_nilai":   float(agg[1] or 0),
            "total_paid":    float(agg[2] or 0),
            "total_owing":   float(agg[3] or 0),
        })

    except Exception as e:
        print(f"Error api_fpb: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


@app.route("/api/fpb/export")
@jwt_required()
def api_fpb_export():
    """Export SEMUA data FPB tanpa limit."""
    if not check_permission("pembelian"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        status    = request.args.get("status", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        where_sql, params_where = _fpb_where_clause(search, date_from, date_to, status)

        sql = f"""
            SELECT {_FPB_SELECT}
            {_FPB_FROM}
            WHERE {where_sql}
            ORDER BY ai.INVOICEDATE DESC, ai.INVOICENO
        """
        cur.execute(sql, params_where)
        rows = cur.fetchall()
        con.close()

        data = _build_fpb_rows(rows)
        return jsonify({"data": filter_record_columns("fpb", data), "total_rows": len(data)})

    except Exception as e:
        print(f"Error api_fpb_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


# ─── EXPORT ENDPOINTS ────────────────────────────────────────────────────────

@app.route("/api/pembelian/export")
@jwt_required()
def api_pembelian_export():
    """Export SEMUA data PO Pembelian tanpa limit."""
    if not check_permission("pembelian"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        conditions = ["1=1"]
        params_where = []

        if search:
            conditions.append("""(
                LOWER(po.PONO)           CONTAINING LOWER(?)
                OR LOWER(pd.NAME)        CONTAINING LOWER(?)
                OR LOWER(det.ITEMNO)     CONTAINING LOWER(?)
                OR LOWER(det.ITEMOVDESC) CONTAINING LOWER(?)
                OR LOWER(rq.REQNO)       CONTAINING LOWER(?)
            )""")
            params_where += [search, search, search, search, search]

        if date_from:
            conditions.append("po.PODATE >= ?")
            params_where.append(date_from)
        if date_to:
            conditions.append("po.PODATE <= ?")
            params_where.append(date_to)

        where_sql = " AND ".join(conditions)

        sql = f"""
            SELECT
                po.PONO, po.PODATE, po.EXPECTED,
                pd.PERSONNO, pd.NAME, po.DESCRIPTION,
                det.ITEMNO, det.ITEMOVDESC,
                det.QUANTITY, det.ITEMUNIT, det.UNITPRICE,
                det.ITEMDISCPC, det.TAXCODES, det.TAXABLEAMOUNT1,
                po.TAX1RATE,
                det.QUANTITY * det.UNITPRICE AS SUBTOTAL,
                rq.REQNO,
                rq.REQDATE
            FROM PO po
            LEFT JOIN PERSONDATA pd ON pd.ID = po.VENDORID
            LEFT JOIN PODET det     ON det.POID = po.POID
            LEFT JOIN REQUISITION rq ON rq.REQID = det.REQID
            WHERE {where_sql}
            ORDER BY po.PODATE DESC, po.PONO, det.SEQ
        """
        cur.execute(sql, params_where)
        rows = cur.fetchall()
        con.close()

        data = []
        for row in rows:
            qty      = float(row[8]  or 0)
            price    = float(row[10] or 0)
            disc_pc  = float(row[11] or 0)
            tax_rate = float(row[14] or 0)
            subtotal = qty * price * (1 - disc_pc / 100)
            ppn_amt  = subtotal * tax_rate / 100 if row[12] and str(row[12]).strip() else 0
            data.append({
                "no_pembelian":     str(row[0] or "").strip(),
                "tgl_pembelian":    str(row[1]) if row[1] else "",
                "tgl_ekspetasi":    str(row[2]) if row[2] else "",
                "no_permintaan":    str(row[16] or "").strip(),
                "tgl_permintaan":   str(row[17]) if row[17] else "",
                "no_pemasok":       str(row[3] or "").strip(),
                "nama_pemasok":     str(row[4] or "").strip(),
                "deskripsi":        str(row[5] or "").strip(),
                "no_barang":        str(row[6] or "").strip(),
                "deskripsi_barang": str(row[7] or "").strip(),
                "qty":              qty,
                "uom":              str(row[9]  or "").strip(),
                "price":            price,
                "disc_pct":         disc_pc,
                "ppn_kode":         str(row[12] or "").strip(),
                "ppn_rate":         tax_rate,
                "ppn_amount":       round(ppn_amt, 2),
                "amount":           round(subtotal + ppn_amt, 2),
            })

        return jsonify({"data": filter_record_columns("penjualan_do", data), "total_rows": len(data)})

    except Exception as e:
        print(f"Error api_pembelian_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


# ─── PENGIRIMAN BARANG (Delivery Order via ARINV + ARINVDET) ─────────────────
#
# Di Easy 6, Delivery Order tidak punya tabel header tersendiri —
# dokumen pengiriman dibuat dari ARINV dengan flag GETFROMDO atau DELIVERYORDER.
# Berdasarkan sample data: query via ARINVDET.SOID → SO untuk dapat No SO & Tgl SO.
#
# Field yang ditampilkan:
#   No Pengiriman  = ar.INVOICENO
#   Tgl Pengiriman = ar.INVOICEDATE
#   No Pelanggan   = pd.PERSONNO
#   Pelanggan      = pd.NAME
#   No PO          = ar.PURCHASEORDERNO
#   No Pesanan     = so.SONO
#   Tgl Pesanan    = so.SODATE
#   Deskripsi      = ar.DESCRIPTION
#   No Barang      = det.ITEMNO
#   Deskripsi Brg  = COALESCE(det.ITEMOVDESC, i.ITEMDESCRIPTION)
#   Qty            = det.QUANTITY
#   UoM            = det.ITEMUNIT

def _do_where_clause(search, date_from, date_to):
    conditions = ["ar.DELIVERYORDER IS NOT NULL AND TRIM(ar.DELIVERYORDER) <> ''"]
    params = []

    if search:
        conditions.append("""(
            LOWER(ar.INVOICENO)         CONTAINING LOWER(?)
            OR LOWER(pd.NAME)           CONTAINING LOWER(?)
            OR LOWER(ar.PURCHASEORDERNO) CONTAINING LOWER(?)
            OR LOWER(so.SONO)           CONTAINING LOWER(?)
            OR LOWER(det.ITEMNO)        CONTAINING LOWER(?)
            OR LOWER(det.ITEMOVDESC)    CONTAINING LOWER(?)
        )""")
        params += [search, search, search, search, search, search]

    if date_from:
        conditions.append("ar.INVOICEDATE >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("ar.INVOICEDATE <= ?")
        params.append(date_to)

    return " AND ".join(conditions), params


_DO_SELECT = """
    ar.INVOICENO,
    ar.INVOICEDATE,
    pd.PERSONNO,
    pd.NAME,
    ar.PURCHASEORDERNO,
    so.SONO,
    so.SODATE,
    ar.DESCRIPTION,
    det.ITEMNO,
    COALESCE(NULLIF(TRIM(det.ITEMOVDESC), ''), i.ITEMDESCRIPTION),
    det.QUANTITY,
    det.ITEMUNIT,
    ar.DELIVERYORDER,
    ar.ARINVOICEID
"""

_DO_FROM = """
    FROM ARINV ar
    LEFT JOIN PERSONDATA pd  ON pd.ID = ar.CUSTOMERID
    LEFT JOIN ARINVDET   det ON det.ARINVOICEID = ar.ARINVOICEID
    LEFT JOIN SO         so  ON so.SOID = det.SOID
    LEFT JOIN ITEM       i   ON i.ITEMNO = det.ITEMNO
"""


def _build_do_rows(rows):
    data = []
    for row in rows:
        data.append({
            "no_pengiriman":    str(row[0]  or "").strip(),
            "tgl_pengiriman":   str(row[1])  if row[1]  else "",
            "no_pelanggan":     str(row[2]  or "").strip(),
            "nama_pelanggan":   str(row[3]  or "").strip(),
            "no_po":            str(row[4]  or "").strip(),
            "no_pesanan":       str(row[5]  or "").strip(),
            "tgl_pesanan":      str(row[6])  if row[6]  else "",
            "deskripsi":        str(row[7]  or "").strip(),
            "no_barang":        str(row[8]  or "").strip(),
            "deskripsi_barang": str(row[9]  or "").strip(),
            "qty":              float(row[10] or 0),
            "uom":              str(row[11] or "").strip(),
            "no_do":            str(row[12] or "").strip(),
        })
    return data


@app.route("/api/penjualan-do")
@jwt_required()
def api_penjualan_do():
    """Daftar Pengiriman Barang dengan pagination."""
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")
        offset    = int(request.args.get("offset", 0))
        limit     = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        where_sql, params_where = _do_where_clause(search, date_from, date_to)

        sql = f"""
            SELECT FIRST ? SKIP ?
                {_DO_SELECT}
            {_DO_FROM}
            WHERE {where_sql}
            ORDER BY ar.INVOICEDATE DESC, ar.INVOICENO, det.SEQ
        """
        cur.execute(sql, [limit, offset] + params_where)
        rows = cur.fetchall()

        # Count distinct DO header
        sql_count = f"""
            SELECT COUNT(DISTINCT ar.ARINVOICEID)
            {_DO_FROM}
            WHERE {where_sql}
        """
        cur.execute(sql_count, params_where)
        total_do = int(cur.fetchone()[0] or 0)

        con.close()

        data = _build_do_rows(rows)
        return jsonify({
            "data":      filter_record_columns("penjualan_do", data),
            "total_rows": len(data),
            "total_do":  total_do,
        })

    except Exception as e:
        print(f"Error api_penjualan_do: {e}")
        return jsonify({"data": [], "total_rows": 0, "total_do": 0, "error": str(e)})


@app.route("/api/penjualan-do/export")
@jwt_required()
def api_penjualan_do_export():
    """Export SEMUA data Pengiriman tanpa limit."""
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search    = request.args.get("search", "")
        date_from = request.args.get("date_from", "")
        date_to   = request.args.get("date_to", "")

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        where_sql, params_where = _do_where_clause(search, date_from, date_to)

        sql = f"""
            SELECT {_DO_SELECT}
            {_DO_FROM}
            WHERE {where_sql}
            ORDER BY ar.INVOICEDATE DESC, ar.INVOICENO, det.SEQ
        """
        cur.execute(sql, params_where)
        rows = cur.fetchall()
        con.close()

        data = _build_do_rows(rows)
        return jsonify({"data": filter_record_columns("penjualan_do", data), "total_rows": len(data)})

    except Exception as e:
        print(f"Error api_penjualan_do_export: {e}")
        return jsonify({"data": [], "total_rows": 0, "error": str(e)})


def _do_register_filters(include_status=True):
    date_from = request.args.get("date_from", "").strip() or "1900-01-01"
    date_to = request.args.get("date_to", "").strip() or datetime.now().strftime("%Y-%m-%d")
    search = request.args.get("search", "").strip()
    status = request.args.get("status", "Menunggu").strip()
    clauses = []
    params = []
    if include_status and status and status.lower() != "all":
        clauses.append("r.STATUSNYA = ?")
        params.append(status)
    if search:
        clauses.append("""(
            pd.PERSONNO CONTAINING ? OR pd.NAME CONTAINING ?
            OR r.INVOICENO CONTAINING ? OR r.PURCHASEORDERNO CONTAINING ?
        )""")
        params.extend([search, search, search, search])
    return date_from, date_to, " AND ".join(clauses) if clauses else "1 = 1", params


def _build_do_register_rows(rows):
    return [{
        "no_pelanggan": str(row[0] or "").strip(),
        "nama_pelanggan": str(row[1] or "").strip(),
        "no_pengiriman": str(row[2] or "").strip(),
        "no_po": str(row[3] or "").strip(),
        "tanggal": str(row[4]) if row[4] else "",
        "nilai_faktur": float(row[5] or 0),
        "status": str(row[6] or "").strip(),
    } for row in rows]


@app.route("/api/penjualan-daftar-do")
@jwt_required()
def api_penjualan_daftar_do():
    """Daftar DO ringkas sesuai kolom report DO Pending."""
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    con = None
    try:
        date_from, date_to, filter_sql, filter_params = _do_register_filters()
        offset = max(0, int(request.args.get("offset", 0)))
        limit = min(200, max(1, int(request.args.get("limit", 20))))
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        from_sql = """
            FROM ARINVLIST(1, ?, ?, 1) r
            LEFT JOIN PERSONDATA pd ON pd.ID = r.CUSTOMERID
        """
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                pd.PERSONNO, pd.NAME, r.INVOICENO, r.PURCHASEORDERNO,
                r.INVOICEDATE, r.INVOICEAMOUNT, r.STATUSNYA
            {from_sql}
            WHERE {filter_sql}
            ORDER BY r.INVOICEDATE DESC, r.INVOICENO
        """, [limit, offset, date_from, date_to] + filter_params)
        rows = cur.fetchall()
        cur.execute(f"SELECT COUNT(*) {from_sql} WHERE {filter_sql}", [date_from, date_to] + filter_params)
        total = int(cur.fetchone()[0] or 0)
        summary_sql = """SELECT
                COUNT(*),
                SUM(CASE WHEN r.STATUSNYA = 'Menunggu' THEN 1 ELSE 0 END),
                SUM(CASE WHEN r.STATUSNYA = 'Diproses' THEN 1 ELSE 0 END),
                SUM(COALESCE(r.INVOICEAMOUNT, 0))
            """
        _, _, summary_filter_sql, summary_filter_params = _do_register_filters(include_status=False)
        cur.execute(
            summary_sql + from_sql + f" WHERE {summary_filter_sql}",
            [date_from, date_to] + summary_filter_params,
        )
        summary_row = cur.fetchone() or (0, 0, 0, 0)
        summary = {
            "total": int(summary_row[0] or 0),
            "menunggu": int(summary_row[1] or 0),
            "diproses": int(summary_row[2] or 0),
            "nilai": float(summary_row[3] or 0),
        }
        data = _build_do_register_rows(rows)
        return jsonify({"data": filter_record_columns("penjualan_do", data), "total": total, "summary": summary})
    except Exception as e:
        app.logger.exception("Gagal memuat Daftar DO")
        return jsonify({"message": "Gagal memuat Daftar DO", "error": str(e)}), 500
    finally:
        if con is not None:
            con.close()


@app.route("/api/penjualan-daftar-do/export")
@jwt_required()
def api_penjualan_daftar_do_export():
    """Export semua DO sesuai filter saat ini."""
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    con = None
    try:
        date_from, date_to, filter_sql, filter_params = _do_register_filters()
        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        cur.execute(f"""
            SELECT pd.PERSONNO, pd.NAME, r.INVOICENO, r.PURCHASEORDERNO,
                   r.INVOICEDATE, r.INVOICEAMOUNT, r.STATUSNYA
            FROM ARINVLIST(1, ?, ?, 1) r
            LEFT JOIN PERSONDATA pd ON pd.ID = r.CUSTOMERID
            WHERE {filter_sql}
            ORDER BY r.INVOICEDATE DESC, r.INVOICENO
        """, [date_from, date_to] + filter_params)
        data = _build_do_register_rows(cur.fetchall())
        return jsonify({"data": filter_record_columns("penjualan_do", data), "total": len(data)})
    except Exception as e:
        app.logger.exception("Gagal export Daftar DO")
        return jsonify({"message": "Gagal export Daftar DO", "error": str(e)}), 500
    finally:
        if con is not None:
            con.close()



# ─── DAFTAR INVOICE PENJUALAN ─────────────────────────────────────────────────
#
# Invoice penjualan di Easy 6 = ARINV dengan:
#   DELIVERYORDER = 1   → sudah ada pengiriman (bukan SO langsung)
#   INVOICETYPE   = 1   → faktur biasa (bukan credit note)
#   ISDP          = 0   → bukan uang muka
#
# Field mapping:
#   No Faktur      = ar.INVOICENO
#   Tgl Faktur     = ar.INVOICEDATE
#   No PO          = ar.PURCHASEORDERNO
#   No Pesanan     = so.SONO   (via ARINVDET.SOID)
#   No Pengiriman  = ar.INVOICENO  (DO = Invoice di Easy 6)
#   No Pelanggan   = pd.PERSONNO
#   Nama Pelanggan = pd.NAME
#   Nilai Faktur   = ar.INVOICEAMOUNT
#   Uang Muka      = ar.DPUSED
#   Nilai Terbayar = ar.PAIDAMOUNT
#   Terhutang      = ar.INVOICEAMOUNT - ar.PAIDAMOUNT - ar.DPUSED
#   Umur           = CURRENT_DATE - ar.INVOICEDATE  (hari)
#   Deskripsi      = ar.DESCRIPTION
#   No Barang      = det.ITEMNO
#   Deskripsi Brg  = COALESCE(det.ITEMOVDESC, i.ITEMDESCRIPTION)

# ─── DAFTAR INVOICE ──────────────────────────────────────────────────────────
#
# Invoice = ARINV dengan GETFROMDO=1, INVOICETYPE=1, ISDP=0
# ARINVDET untuk invoice ini SELALU KOSONG — detail ada di DO-nya.
#
# No Pengiriman = Subquery ke ARINV DO (DELIVERYORDER=1, match CUSTOMERID+PO)
# No Pesanan    = Subquery ke ARINV DO → ARINVDET DO → SO.SONO
# Terhutang     = ar.OWING (reliable untuk GETFROMDO=1)

def _inv_where(search, date_from, date_to, only_owing):
    cond   = ["ar.GETFROMDO = 1", "ar.INVOICETYPE = 1",
               "(ar.ISDP IS NULL OR ar.ISDP = 0)"]
    params = []

    if search:
        cond.append("""(
            LOWER(ar.INVOICENO)          CONTAINING LOWER(?)
            OR LOWER(pd.PERSONNO)        CONTAINING LOWER(?)
            OR LOWER(pd.NAME)            CONTAINING LOWER(?)
            OR LOWER(ar.PURCHASEORDERNO) CONTAINING LOWER(?)
        )""")
        params += [search] * 4

    if date_from:
        cond.append("ar.INVOICEDATE >= ?"); params.append(date_from)
    if date_to:
        cond.append("ar.INVOICEDATE <= ?"); params.append(date_to)
    if only_owing:
        cond.append("ar.OWING > 0")

    return " AND ".join(cond), params


_INV_FROM = """
    FROM ARINV ar
    LEFT JOIN PERSONDATA pd ON pd.ID = ar.CUSTOMERID
"""

_INV_SELECT = """
    ar.ARINVOICEID,
    ar.INVOICENO,
    ar.INVOICEDATE,
    ar.PURCHASEORDERNO,
    ar.INVOICEAMOUNT,
    ar.PAIDAMOUNT,
    COALESCE(ar.DPUSED, 0)       AS DPUSED,
    ar.OWING,
    (CURRENT_DATE - ar.INVOICEDATE) AS UMUR_HARI,
    ar.DESCRIPTION,
    pd.PERSONNO,
    pd.NAME,
    (SELECT FIRST 1 do1.INVOICENO
     FROM ARINV do1
     WHERE do1.CUSTOMERID      = ar.CUSTOMERID
       AND do1.PURCHASEORDERNO = ar.PURCHASEORDERNO
       AND do1.DELIVERYORDER   = 1
       AND do1.INVOICETYPE     = 1
     ORDER BY do1.INVOICEDATE DESC)  AS NO_PENGIRIMAN,
    (SELECT FIRST 1 so1.SONO
     FROM ARINV do2
     JOIN ARINVDET det2 ON det2.ARINVOICEID = do2.ARINVOICEID
     JOIN SO so1        ON so1.SOID          = det2.SOID
     WHERE do2.CUSTOMERID      = ar.CUSTOMERID
       AND do2.PURCHASEORDERNO = ar.PURCHASEORDERNO
       AND do2.DELIVERYORDER   = 1
       AND do2.INVOICETYPE     = 1
     ORDER BY do2.INVOICEDATE DESC)  AS NO_PESANAN
"""


def _build_inv_rows(rows):
    data = []
    for r in rows:
        terhutang = float(r[7] or 0)
        umur      = int(r[8]  or 0)

        if terhutang <= 0:
            umur_label, umur_color = "Lunas",         "success"
        elif umur <= 30:
            umur_label, umur_color = f"{umur} hari",  "warning"
        elif umur <= 60:
            umur_label, umur_color = f"{umur} hari",  "orange"
        else:
            umur_label, umur_color = f"{umur} hari",  "error"

        data.append({
            "no_faktur":      str(r[1]  or "").strip(),
            "tgl_faktur":     str(r[2])  if r[2]  else "",
            "no_po":          str(r[3]  or "").strip(),
            "nilai_faktur":   float(r[4]  or 0),
            "nilai_terbayar": float(r[5]  or 0),
            "uang_muka":      float(r[6]  or 0),
            "terhutang":      round(terhutang, 2),
            "umur_hari":      umur,
            "umur_label":     umur_label,
            "umur_color":     umur_color,
            "deskripsi":      str(r[9]  or "").strip(),
            "no_pelanggan":   str(r[10] or "").strip(),
            "nama_pelanggan": str(r[11] or "").strip(),
            "no_pengiriman":  str(r[12] or "").strip(),
            "no_pesanan":     str(r[13] or "").strip(),
        })
    return data


@app.route("/api/invoice")
@jwt_required()
def api_invoice():
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search     = request.args.get("search", "")
        date_from  = request.args.get("date_from", "")
        date_to    = request.args.get("date_to", "")
        only_owing = request.args.get("only_owing", "") == "1"
        offset     = int(request.args.get("offset", 0))
        limit      = int(request.args.get("limit", 50))

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()

        where_sql, params_where = _inv_where(search, date_from, date_to, only_owing)

        # Total & summary (pure header — no join ke ARINVDET)
        cur.execute(f"""
            SELECT COUNT(*),
                   SUM(ar.INVOICEAMOUNT),
                   SUM(ar.PAIDAMOUNT),
                   SUM(COALESCE(ar.DPUSED, 0)),
                   SUM(ar.OWING)
            {_INV_FROM}
            WHERE {where_sql}
        """, params_where)
        smr = cur.fetchone()
        total_rows   = int(smr[0] or 0)
        total_faktur = total_rows      # 1 baris = 1 faktur (no join ke det)
        summary = {
            "total_nilai":     float(smr[1] or 0),
            "total_terbayar":  float(smr[2] or 0),
            "total_dp":        float(smr[3] or 0),
            "total_terhutang": float(smr[4] or 0),
        }

        # Data utama
        cur.execute(f"""
            SELECT FIRST ? SKIP ?
                {_INV_SELECT}
            {_INV_FROM}
            WHERE {where_sql}
            ORDER BY ar.INVOICEDATE DESC, ar.INVOICENO
        """, [limit, offset] + params_where)
        rows = cur.fetchall()
        con.close()

        return jsonify({
            "data":         filter_record_columns("invoice", _build_inv_rows(rows)),
            "total":        total_rows,
            "total_faktur": total_faktur,
            "summary":      summary,
        })

    except Exception as e:
        print(f"Error api_invoice: {e}")
        return jsonify({"data": [], "total": 0, "total_faktur": 0,
                        "summary": {}, "error": str(e)})


@app.route("/api/invoice/export")
@jwt_required()
def api_invoice_export():
    if not check_permission("penjualan"):
        return jsonify({"message": "Akses ditolak"}), 403
    try:
        search     = request.args.get("search", "")
        date_from  = request.args.get("date_from", "")
        date_to    = request.args.get("date_to", "")
        only_owing = request.args.get("only_owing", "") == "1"

        con = fdb.connect(**DB_CONFIG)
        cur = con.cursor()
        where_sql, params_where = _inv_where(search, date_from, date_to, only_owing)

        cur.execute(f"""
            SELECT {_INV_SELECT}
            {_INV_FROM}
            WHERE {where_sql}
            ORDER BY ar.INVOICEDATE DESC, ar.INVOICENO
        """, params_where)
        rows = cur.fetchall()
        con.close()

        return jsonify({"data": filter_record_columns("invoice", _build_inv_rows(rows)), "total": len(rows)})

    except Exception as e:
        print(f"Error api_invoice_export: {e}")
        return jsonify({"data": [], "total": 0, "error": str(e)})


# ─── BACKGROUND SYNC ─────────────────────────────────────────────────────────

def background_sync():
    last_data = []
    while True:
        current_data = get_stock_data()
        check_new_items()
        if current_data != last_data:
            socketio.emit("stock_update", current_data)
            last_data = current_data
        time.sleep(BACKGROUND_SYNC_INTERVAL)


def _nats_chunk(items, size):
    for index in range(0, len(items), size):
        yield index // size, items[index:index + size]


def _spk_summary_row(row):
    qty = float(row[7] or 0)
    qty_produced = float(row[15] or 0)
    is_finished = qty <= 0 or qty_produced + 0.0001 >= qty
    if is_finished and qty_produced > 0:
        status = "Selesai"
    elif qty_produced > 0:
        status = "In Progress"
    else:
        status = "Belum Mulai"

    return {
        "wodet_id": int(row[0] or 0),
        "no_perintah_kerja": str(row[1] or "").strip(),
        "no_pesanan": str(row[12] or "").strip(),
        "no_po": str(row[13] or "").strip(),
        "tanggal": str(row[2]) if row[2] else "",
        "estimasi_selesai": str(row[3]) if row[3] else "",
        "tgl_selesai_produksi": str(row[14]) if row[14] and is_finished else "",
        "deskripsi_pekerjaan": str(row[6] or "").strip(),
        "no_barang": str(row[5] or "").strip(),
        "nama_barang": str(row[10] or "").strip(),
        "qty": qty,
        "uom": str(row[8] or "").strip(),
        "qty_hasil_produksi": qty_produced,
        "production_status": status,
    }


def get_spk_summary_data():
    """Return active SPK items whose work order date is today."""
    today = datetime.now().date()
    con = fdb.connect(**DB_CONFIG)
    try:
        cur = con.cursor()
        cur.execute("""
            SELECT FIRST ?
                det.ID AS WODET_ID,
                w.WONO,
                w.WODATE,
                w.EXPECTEDDATE,
                w.DESCRIPTION,
                det.ITEMNO,
                det.JOBDESCRIPTION,
                det.QUANTITY,
                det.UNIT,
                det.STATUS,
                i.ITEMDESCRIPTION,
                i.TIPEPERSEDIAAN,
                so.SONO,
                so.PONO,
                (SELECT MAX(pr.RESULTDATE)
                 FROM PRODRESULTDET prd
                 JOIN PRODRESULT pr ON pr.ID = prd.PRODRESULTID
                 WHERE prd.WODETID = det.ID),
                (SELECT SUM(COALESCE(prd.QUANTITY, 0))
                 FROM PRODRESULTDET prd
                 WHERE prd.WODETID = det.ID)
            FROM WO w
            LEFT JOIN WODET det ON det.WOID = w.ID
            LEFT JOIN SO so ON so.SOID = det.SOID
            LEFT JOIN ITEM i ON i.ITEMNO = det.ITEMNO
            WHERE w.WODATE >= ?
              AND w.WODATE < ?
              AND COALESCE(det.QUANTITY, 0) > 0
              AND COALESCE(
                  (SELECT SUM(COALESCE(prd.QUANTITY, 0))
                   FROM PRODRESULTDET prd
                   WHERE prd.WODETID = det.ID),
                  0
              ) < COALESCE(det.QUANTITY, 0)
            ORDER BY w.WODATE DESC, w.WONO, det.NOJOB, det.ID
        """, [
            NATS_PRODUCTION_LIMIT,
            today,
            today + timedelta(days=1),
        ])
        return [_spk_summary_row(row) for row in cur.fetchall()]
    finally:
        con.close()


def nats_sync():
    publisher = nats_publisher.get_publisher() if nats_publisher else None
    if publisher is None:
        app.logger.warning("NATS publisher tidak tersedia; nats_sync nonaktif")
        return

    subject = f"{NATS_STOCK_SUBJECT}.replace"
    while True:
        try:
            result = get_stock_item_material_data(
                search="", offset=0, limit=NATS_LIMIT,
                filters=None, sort_field="", sort_order="", aggregate=True,
            )
            rows = result.get("data", []) if isinstance(result, dict) else []
            chunks = list(_nats_chunk(rows, NATS_CHUNK_SIZE))
            total = len(rows)
            for chunk_index, chunk in chunks:
                payload = {
                    "action": "replace",
                    "chunk_index": chunk_index,
                    "chunk_total": len(chunks),
                    "chunk_size": NATS_CHUNK_SIZE,
                    "total_rows": total,
                    "data": chunk,
                }
                publisher.publish(subject, payload)
            app.logger.info(
                "NATS sync published subject=%s rows=%d chunks=%d",
                subject, total, len(chunks),
            )
        except Exception as exc:
            app.logger.exception("NATS sync gagal: %s", exc)
        time.sleep(NATS_SYNC_INTERVAL)


def nats_spk_sync():
    publisher = nats_publisher.get_publisher() if nats_publisher else None
    if publisher is None:
        app.logger.warning("NATS publisher tidak tersedia; nats_spk_sync nonaktif")
        return

    subject = f"{NATS_PRODUCTION_SUBJECT}.replace"
    while True:
        try:
            rows = get_spk_summary_data()
            snapshot_id = (
                f"spk-{datetime.utcnow().strftime('%Y%m%dT%H%M%S')}-"
                f"{uuid.uuid4().hex[:8]}"
            )
            generated_at = datetime.utcnow().isoformat(timespec="seconds") + "Z"
            chunks = list(_nats_chunk(rows, NATS_CHUNK_SIZE))
            if not chunks:
                chunks = [(0, [])]
            for chunk_index, chunk in chunks:
                publisher.publish(subject, {
                    "schema_version": 1,
                    "event_type": "spk.summary.snapshot",
                    "action": "replace",
                    "snapshot_id": snapshot_id,
                    "generated_at": generated_at,
                    "chunk_index": chunk_index,
                    "chunk_total": len(chunks),
                    "total_rows": len(rows),
                    "data": chunk,
                })
            app.logger.info(
                "NATS SPK sync published subject=%s rows=%d chunks=%d snapshot_id=%s",
                subject, len(rows), len(chunks), snapshot_id,
            )
        except Exception as exc:
            app.logger.exception("NATS SPK sync gagal: %s", exc)
        time.sleep(NATS_SYNC_INTERVAL)

configure_swagger(app)


if __name__ == "__main__":
    init_db()
    if BACKGROUND_SYNC_ENABLED:
        thread = threading.Thread(target=background_sync)
        thread.daemon = True
        thread.start()
    if NATS_ENABLED:
        nats_thread = threading.Thread(target=nats_sync)
        nats_thread.daemon = True
        nats_thread.start()
        nats_spk_thread = threading.Thread(target=nats_spk_sync)
        nats_spk_thread.daemon = True
        nats_spk_thread.start()
    if NATS_DELIVERY_COST_ENABLED and delivery_order_consumer is not None:
        ensure_delivery_order_cost_table()
        delivery_order_thread = threading.Thread(target=delivery_order_consumer)
        delivery_order_thread.daemon = True
        delivery_order_thread.start()
    print(f"Server jalan di http://0.0.0.0:{BACKEND_PORT}", flush=True)
    print(f"Akses dari jaringan lokal: http://<IP-komputer-ini>:{BACKEND_PORT}", flush=True)
    socketio.run(app, host="0.0.0.0", debug=False, port=BACKEND_PORT, allow_unsafe_werkzeug=True)
