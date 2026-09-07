from flask import Flask, jsonify, request
from flask_cors import CORS
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import calendar
import xmlrpc.client
import smtplib
import base64
import re
import time
import copy
import json
import threading
import socket
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from dotenv import load_dotenv
import os

load_dotenv()

app = Flask(__name__)
CORS(app, resources={
    r"/*": {
        "origins": [
            "https://fiberpro.com.pe",
            "https://legal.fiberpro.com.pe",
            "https://back-legal.fiberpro.com.pe",
            "http://0.0.0.0:5010",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "https://legal-apis.fiberpro.com.pe",
        ]
    }
})

# Guardrails para cortar consultas complejas/lentas.
ODOO_RPC_TIMEOUT_SECONDS = 8
MAX_QUERY_STRING_LENGTH = 1500
MAX_NOMBRES_VALUES = 20

# Timeout global de sockets (incluye XML-RPC a Odoo).
socket.setdefaulttimeout(ODOO_RPC_TIMEOUT_SECONDS)

url = os.environ['ODOO_URL'].rstrip('/')
db = os.environ['ODOO_DB']
username = os.environ['ODOO_USER']
password = os.environ['ODOO_PASSWORD']

common = xmlrpc.client.ServerProxy('{}/xmlrpc/2/common'.format(url))

print(common.version())

uid = common.authenticate(db, username, password, {})

print(uid)

models = xmlrpc.client.ServerProxy('{}/xmlrpc/2/object'.format(url))
LOCAL_TZ = ZoneInfo('America/Lima')

# Cache simple en memoria para catálogos de lectura frecuente.
_response_cache = {}
_cache_lock = threading.Lock()

@app.before_request
def reject_complex_queries():
    # Limita URLs con demasiados filtros/condiciones para proteger workers.
    if len(request.query_string or b'') > MAX_QUERY_STRING_LENGTH:
        return jsonify({
            'error': 'Consulta demasiado compleja',
            'message': f'La URL supera {MAX_QUERY_STRING_LENGTH} caracteres. Simplifique los filtros.'
        }), 413

    # Evita listas gigantes de supervisores en endpoints que usan ?nombres=...
    nombres = request.args.get('nombres')
    if nombres:
        count = len([n.strip() for n in nombres.split(',') if n.strip()])
        if count > MAX_NOMBRES_VALUES:
            return jsonify({
                'error': 'Consulta demasiado compleja',
                'message': f'Solo se permiten hasta {MAX_NOMBRES_VALUES} valores en nombres.'
            }), 400

@app.errorhandler(socket.timeout)
def handle_socket_timeout(_error):
    return jsonify({
        'error': 'Tiempo de espera agotado',
        'message': f'La consulta superó {ODOO_RPC_TIMEOUT_SECONDS}s y fue cortada para proteger el servicio.'
    }), 504

def to_odoo_utc_datetime(request_time=None):
    """
    Odoo guarda datetime en UTC. Esta función recibe hora local (Lima) y la convierte a UTC.
    """
    if not request_time:
        local_now = datetime.now(LOCAL_TZ)
        return local_now.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    raw_time = request_time.strip()

    # HH:MM o HH:MM:SS => se asume fecha de hoy en Lima.
    if re.match(r'^\d{2}:\d{2}(:\d{2})?$', raw_time):
        today = datetime.now(LOCAL_TZ).strftime('%Y-%m-%d')
        if len(raw_time) == 5:
            raw_time = f"{today} {raw_time}:00"
        else:
            raw_time = f"{today} {raw_time}"
        local_dt = datetime.strptime(raw_time, '%Y-%m-%d %H:%M:%S').replace(tzinfo=LOCAL_TZ)
        return local_dt.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    # YYYY-MM-DD HH:MM(:SS) o YYYY-MM-DDTHH:MM(:SS) => se asume Lima.
    if re.match(r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?$', raw_time):
        normalized = raw_time.replace('T', ' ')
        if len(normalized) == 16:
            normalized = f"{normalized}:00"
        local_dt = datetime.strptime(normalized, '%Y-%m-%d %H:%M:%S').replace(tzinfo=LOCAL_TZ)
        return local_dt.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    # ISO8601 con zona (ej: 2026-02-07T16:07:04-05:00 o Z)
    try:
        iso_dt = datetime.fromisoformat(raw_time.replace('Z', '+00:00'))
        if iso_dt.tzinfo is not None:
            return iso_dt.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    except ValueError:
        pass

    raise ValueError('Formato de hora inválido. Use HH:MM, HH:MM:SS o YYYY-MM-DD HH:MM(:SS).')

def get_pagination(default_limit=100, max_limit=300):
    raw_limit = request.args.get('limit', default_limit)
    raw_offset = request.args.get('offset', 0)

    try:
        limit = int(raw_limit)
        offset = int(raw_offset)
    except (TypeError, ValueError):
        raise ValueError('Parámetros de paginación inválidos: limit y offset deben ser enteros.')

    if limit < 1:
        raise ValueError('El parámetro limit debe ser mayor a 0.')
    if offset < 0:
        raise ValueError('El parámetro offset debe ser mayor o igual a 0.')

    return min(limit, max_limit), offset

def execute_kw_cached(model, method, args, kwargs=None, ttl=60):
    if kwargs is None:
        kwargs = {}
    if ttl <= 0:
        return models.execute_kw(db, uid, password, model, method, args, kwargs)

    cache_key_payload = {
        'model': model,
        'method': method,
        'args': args,
        'kwargs': kwargs,
    }
    cache_key = json.dumps(cache_key_payload, sort_keys=True, default=str)
    now = time.time()

    with _cache_lock:
        entry = _response_cache.get(cache_key)
        if entry and entry['expires_at'] > now:
            return copy.deepcopy(entry['value'])

    value = models.execute_kw(db, uid, password, model, method, args, kwargs)
    with _cache_lock:
        _response_cache[cache_key] = {
            'value': copy.deepcopy(value),
            'expires_at': now + ttl,
        }
    return value

@app.route('/api/crear', methods=['POST'])
def create_x_landing_page():
    # Obtener los datos JSON
    data = request.json
    file_base64 = data.get('file')

    if not file_base64:
        return jsonify({"error": "No file provided"}), 400

    try:
        # Crear el ticket en Odoo (modelo helpdesk.ticket)
        new_x_landing_page_id = models.execute_kw(
            db, uid, password, 'helpdesk.ticket', 'create', [{
                'name': "RECLAMO PRUEBA",
                'x_studio_observacion_aacc': "TEST TEST",
                'x_studio_observacion_noc': "TEST TEST",
                'x_studio_archivo_1': file_base64,  # El archivo en Base64
            }])

        # Retornar el ID del registro creado
        return jsonify({'id': new_x_landing_page_id, 'message': 'x_landing_page created successfully'}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route('/api/leads2', methods=['POST'])
def add_lead():
    lead = request.json

    # Validar que DNI y teléfono estén presentes
    if not lead.get('dni') or not lead.get('telefono'):
        return jsonify({'message': "Por favor, complete ambos campos: DNI y teléfono."}), 400

    # Buscar registros existentes por DNI o teléfono
    existing_leads = models.execute_kw(
        db, uid, password,
        'x_landing_page', 'search_read',
        [[
            '|',
            ['x_name', '=', lead['dni']],
            ['x_studio_celular', '=', lead['telefono']]
        ]],
        {'fields': ['id', 'x_studio_stage_id']}
    )

    # Verificar si alguno tiene un stage distinto de 1 o 2
    bloqueados = [
        l for l in existing_leads
        if (
            l.get('x_studio_stage_id')
            and l.get('x_studio_stage_id')[0] not in [1, 2]
        )
    ]

    if bloqueados:
        return jsonify({
            'message': "Estimado cliente, el DNI o el teléfono proporcionado ya se encuentran registrados."
        }), 400

    # Construir nuevo registro
    body = {
        'x_name': lead['dni'],
        'x_studio_celular': lead['telefono'],
        'x_studio_pp': bool(lead.get('x_studio_pp', False)),
        'x_studio_tdp': bool(lead.get('x_studio_tdp', False)),
    }

    print("Payload:", body)

    # Crear nuevo registro
    new_record_id = models.execute_kw(db, uid, password, 'x_landing_page', 'create', [body])

    return jsonify({
        'message': "Gracias por contactarnos. Nos comunicaremos con usted en breve."
    }), 201

@app.route('/api/landing_page', methods=['POST'])
def create_landing_page():
    data = request.json or {}

    # Validación mínima
    if not data.get('x_name') or not data.get('x_studio_celular'):
        return jsonify({
            'message': "Por favor, complete ambos campos: x_name y x_studio_celular."
        }), 400

    body = {
        'x_name': data['x_name'],
        'x_studio_celular': data['x_studio_celular'],
        'x_studio_pp': bool(data.get('x_studio_pp', False)),
        'x_studio_tdp': bool(data.get('x_studio_tdp', False)),
    }

    try:
        new_record_id = models.execute_kw(
            db, uid, password,
            'x_landing_page', 'create',
            [body]
        )
    except xmlrpc.client.Fault as error:
        return jsonify({
            'error': 'Odoo rechazó la operación',
            'message': error.faultString
        }), 502
    except Exception as error:
        return jsonify({
            'error': 'No se pudo conectar con Odoo',
            'message': str(error)
        }), 502

    return jsonify({
        'id': new_record_id,
        'message': 'x_landing_page creado correctamente'
    }), 201

@app.route('/api/leads', methods=['GET'])
def get_leads():
    try:
        limit, offset = get_pagination(default_limit=100, max_limit=500)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    stage_id = request.args.get('stage_id', type=int)
    dni = request.args.get('dni')
    phone = request.args.get('telefono')

    domain = []
    if stage_id is not None:
        domain.append(('x_studio_stage_id', '=', stage_id))
    if dni:
        domain.append(('x_name', '=', dni))
    if phone:
        domain.append(('x_studio_celular', '=', phone))

    fields = [
        'id',
        'x_name',
        'x_studio_celular',
        'x_studio_stage_id',
        'create_date',
    ]

    models_data = models.execute_kw(
        db, uid, password,
        'x_landing_page', 'search_read',
        [domain],
        {
            'fields': fields,
            'limit': limit,
            'offset': offset,
            'order': 'create_date desc, id desc',
        }
    )
    return jsonify({
        'message': 'Datos obtenidos satisfactoriamente',
        'limit': limit,
        'offset': offset,
        'count': len(models_data),
        'data': models_data
    })

@app.route('/api/validardni/<docu>', methods=['GET'])
def ver_cliente_reclamo(docu):
    try:
       #def validate_partner(document_number):
        sale_subscription = models.execute_kw(db, uid, password, 'res.partner', 'search_read', [[['vat', 'ilike', docu]]],
                                            {'fields': ['name', 'vat']})
        if sale_subscription:
            return jsonify({'message': 'Dni existente en FiberPro', 'data': sale_subscription})
        else:
            return jsonify({'message': 'No se encontró ningún cliente con el número de documento proporcionado', 'data': None})
    except Exception as e:
        return jsonify({'message': 'Error al buscar cliente', 'error': str(e)})

#EXISTE CLIENTE
@app.route('/existecliente/<docu>', methods=['GET'])
def ver_cliente(docu):
    try:
        list_cliente = []
        fields_task = ['id','name', 'x_studio_nro_de_documento', 'x_plan_actual_id', 'stage_id', 'partner_shipping_id', 'x_studio_adeudo_total_cliente']
        domain = [('x_studio_nro_de_documento', '=', docu),('plan_id','!=', False),('stage_id','!=', False)]
        get_cliente = models.execute_kw(db, uid, password, 'sale.order', 'search_read', [domain], {'fields': fields_task})

        if get_cliente:
            for task in get_cliente:
                # Dividir el campo partner_shipping_id si contiene comas
                partner_shipping_ids_split = ['Sin Dato', 'Sin Dato']
                if 'partner_shipping_id' in task and task['partner_shipping_id']:
                    partner_shipping_ids = task['partner_shipping_id'][1]
                    partner_shipping_ids_split = partner_shipping_ids.split(', ') if ', ' in partner_shipping_ids else [partner_shipping_ids]

                dict_cliente ={'id': task.get('id'),
                    'name': task.get('name', 'Sin Dato'),
                    'x_studio_nro_de_documento': task.get('x_studio_nro_de_documento', 'Sin Dato'),
                    'x_studio_adeudo_total_cliente': task.get('x_studio_adeudo_total_cliente', 'Sin Dato'),
                    'x_plan_actual_id': task.get('x_plan_actual_id', ['Sin Dato'])[1],
                    'cod_direccion': task.get('partner_shipping_id',['Sin dato'])[0],
                    'stage_id': task.get('stage_id', ['Sin Dato'])[1],
                    'x_studio_nombre_cliente': partner_shipping_ids_split[0],
                    'x_studio_direccion_servicio': partner_shipping_ids_split[1]
                }
                list_cliente.append(dict_cliente)

            if list_cliente:
                messages = [
                    f"Estimado {cliente['x_studio_nro_de_documento']}, que direccion de servicio desea consultar:  {cliente['x_studio_direccion_servicio']} -  {cliente['stage_id']}" 
                    for cliente in list_cliente
                ]
                response_data = {
                    'message': ' || '.join(messages),  # Usar salto de línea para separar los mensajes
                    'data': list_cliente
                }
            else:
                response_data = {
                    'message': 'No existe cliente',
                }

        else:
            response_data = {
                'message': 'No existe cliente',
            }

        return jsonify(response_data), 200
    except Exception as e:
        error_data = {
            'message': 'Error al buscar cliente',
            'error': str(e)
        }
        return jsonify(error_data), 500

#CLIENTE INCIDENCIAS
@app.route('/incidencias/<int:id>', methods=['GET'])
def get_incidencias(id):
    try:
        list_detalle = []
        fields_task = [
            'x_studio_stage_id', 
            'x_studio_nro_de_documento',
            'x_studio_helpdesk_id',
            'x_studio_partner_shipping_id',
            'x_studio_plan_vigente'
        ]
        domain = [
            ('x_studio_stage_id', 'ilike', 'En Proceso'),
            '|',  # Operador OR
            ('x_name', 'ilike', 'incidencia'),
            ('x_name', 'ilike', 'suspension'),
            ('x_studio_partner_shipping_id', '=', id)
        ]

        # Ejecutar la búsqueda
        get_detalle = models.execute_kw(db, uid, password, 'x_detalle_de_ticket', 'search_read', [domain], {'fields': fields_task})

        if get_detalle:
            for task in get_detalle:
                helpdesk_id_number = 'Sin Dato'

                # Comprobar si 'x_studio_helpdesk_id' existe y es una lista con al menos dos elementos
                if 'x_studio_helpdesk_id' in task and isinstance(task['x_studio_helpdesk_id'], list) and len(task['x_studio_helpdesk_id']) >= 2:
                    helpdesk_name = task['x_studio_helpdesk_id'][1]
                    # Buscar el patrón NOC123
                    match = re.search(r'NOC(\d+)', helpdesk_name)
                    if match:
                        helpdesk_id_number = f"NOC{match.group(1)}"
                    # else:
                    #     # Si no se encuentra el patrón NOC123, tomar los primeros 17 caracteres
                    #     helpdesk_id_number = helpdesk_name[:17]
                else:
                    # Si 'x_studio_helpdesk_id' no está en el formato esperado, se establece como 'Sin Dato'
                    helpdesk_id_number = 'Sin Dato'

                # Dividir el campo x_studio_partner_shipping_id si contiene comas
                if 'x_studio_partner_shipping_id' in task and task['x_studio_partner_shipping_id']:
                    partner_shipping_ids = task['x_studio_partner_shipping_id'][1]
                    # Asumimos que los datos están separados por comas y dividimos en una lista
                    partner_shipping_ids_split = partner_shipping_ids.split(', ')
                else:
                    partner_shipping_ids_split = ['Sin Dato', 'Sin Dato']

                dict_detalle = {
                    'x_studio_stage_id': task['x_studio_stage_id'],
                    'x_studio_nro_de_documento': task['x_studio_nro_de_documento'],
                    'x_studio_helpdesk_number': helpdesk_id_number,
                    'x_studio_nombre_cliente': partner_shipping_ids_split[0],
                    'x_studio_direccion_servicio': partner_shipping_ids_split[1],  # Renombrado y dividido
                    'x_studio_plan_vigente': task['x_studio_plan_vigente'][1] if task['x_studio_plan_vigente'] else 'Sin Dato'
                }
                list_detalle.append(dict_detalle)
                print("CODIGO",helpdesk_id_number)
            # Construir los mensajes de acuerdo a la cantidad de servicios
            if list_detalle:
                messages = []
                for cliente in list_detalle:
                    if cliente.get('x_studio_helpdesk_number') != 'Sin Dato':
                        message = (f"Estimado {cliente['x_studio_nombre_cliente']}, con dirección {cliente['x_studio_direccion_servicio']}, "
                                   f" le informamos que su servicio está dentro de la avería masiva con el código {cliente['x_studio_helpdesk_number']}.")
                    else:
                        message = (f"Estimado {cliente['x_studio_nombre_cliente']}, con dirección {cliente['x_studio_direccion_servicio']}. "
                                   f"le informamos que su servicio está suspendido por falta de pago.")
                    messages.append(message)

                response_data = {
                    'message': ' || '.join(messages),
                    'data': list_detalle
                }
            else:
                response_data = {
                    'message': f'No se encontraron incidencias para el servicio',
                    'data': None
                }

        else:
            response_data = {
                'message': f'No se encontraron incidencias para el servicio',
                'data': None
            }

        return jsonify(response_data)

    except Exception as e:
        error_data = {
            'message': 'Error al buscar incidencias',
            'error': str(e)
        }
        return jsonify(error_data)
    
@app.route('/mockupnoc/<int:id>', methods=['GET'])
def get_instalacion_por_id(id):
    try:
        fields_to_read = [
            #DATOS CLIENTE
            'x_studio_nro_de_documento',
            'x_studio_subscription_id',
            'partner_id',
            'x_studio_fecha_planificada',
            'x_studio_estado_sus',
            'x_partner_phone',
            'partner_mobile',
            'x_studio_nombre_direccion',
            # '',
            # '',
            #DATOS DE INTERNET
            'x_studio_pon_log_id',
            'x_studio_router_id',
            # 'x_studio_tecnico_noc_id',
            # 'x_studio_port',
            'x_studio_name_mk',
            'x_studio_troncal',
            'x_studio_nro_hilo',
            'x_studio_service_port',
            'x_studio_plan_id',
            'x_studio_caja',
            'x_studio_puerto_de_caja',
            'x_studio_producto_adicional_id',
            'x_studio_mac_noc',
            'x_studio_mac_tv',
            'x_studio_mac_tv_2',
            'x_studio_mac_tv_3',
            'x_studio_mac_tv_4'
            #DATOS COMANDOS
            # 'x_studio_comandos_olt',
            # 'x_studio_pack3',
            # 'x_studio_add_mk',
            # 'x_studio_vlan_id',
            # 'x_studio_olt'
        ]

        # Buscar la tarea específica por id
        domain_servicios = [['x_studio_partner_shipping_id', '=', id], ['project_id', '=', 1]]
        instalaciones = models.execute_kw(db, uid, password, 'project.task', 'search_read', [domain_servicios], {'fields': fields_to_read})
        if not isinstance(instalaciones, list) or not instalaciones:
            return jsonify({'error': 'No se encontró la instalación'}), 404

        # Tomar la primera (y única) instalación
        instalacion = instalaciones[0]
        # print(instalacion)

        olt_ids = [olt_id for olt_id in instalacion.get('x_studio_subscription_id', []) if isinstance(olt_id, int)]
        domain_olt = [['id', 'in', olt_ids]]
        get_olt = models.execute_kw(db, uid, password, 'sale.order', 'search_read', [domain_olt], {'fields': ['name']})
        code = get_olt[0]['name'] if get_olt else 'Sin Dato'
        # print('OLT',get_olt)
        # Filtrar IDs válidos para partner_id
        num_ids = [num_id for num_id in instalacion.get('partner_id', []) if isinstance(num_id, int)]
        domain_num = [['id', 'in', num_ids]]
        get_num = models.execute_kw(db, uid, password, 'res.partner', 'search_read', [domain_num], {'fields': ['x_studio_otros_telefonos']})
        otrostelefonos = get_num[0]['x_studio_otros_telefonos'] if get_num else 'Sin Dato'
        # print('NUM',otrostelefonos)
        # Construir el diccionario con los datos de la instalación
        # if instalacion.get('x_studio_estado_sus', [None])[0] == 2:
        dict_instalacion = {
            'DNI/RUC': instalacion['x_studio_nro_de_documento'] if instalacion['x_studio_nro_de_documento'] else 'Sin Dato',
            'Referencia': code or 'Sin Dato',
            'Fecha Planificada': instalacion['x_studio_fecha_planificada'] if instalacion['x_studio_fecha_planificada'] else 'Sin Dato',
            'Cliente' : instalacion['partner_id'][1] if instalacion['partner_id'] else 'Sin Dato',
            'Estado Sus' : instalacion['x_studio_estado_sus'][1] if instalacion['x_studio_estado_sus'] else 'Sin Dato',
            'Telefono': instalacion['x_partner_phone'] if instalacion['x_partner_phone'] else 'Sin Dato',
            'Movil': instalacion[ 'partner_mobile'] if instalacion['partner_mobile'] else 'Sin Dato',
            'Otros telefonos': otrostelefonos or 'Sin Dato',
            'Nombre Direccion': instalacion[ 'x_studio_nombre_direccion'] if instalacion['x_studio_nombre_direccion'] else 'Sin Dato',
            # 'x_studio_tecnico_noc_id': instalacion.get('x_studio_tecnico_noc_id', [None])[1] or 'Sin Dato',
            # 'x_studio_port': instalacion.get('x_studio_port', [None])[1] or 'Sin Dato',
            'Pon Log': instalacion['x_studio_pon_log_id'][1] if instalacion['x_studio_pon_log_id'] else 'Sin Dato',
            # 'Mikrotik': name_mkt or 'Sin Dato',
            'Mikrotik': instalacion['x_studio_router_id'][1] if instalacion['x_studio_router_id'] else 'Sin Dato',
            'Name MK': instalacion['x_studio_name_mk'] if instalacion['x_studio_name_mk'] else 'Sin Dato',
            'Troncal': instalacion['x_studio_troncal'] if instalacion['x_studio_troncal'] else 'Sin Dato',
            'Nro hilo': instalacion['x_studio_nro_hilo'] if instalacion['x_studio_nro_hilo'] else 'Sin Dato',
            'Service Port': instalacion['x_studio_service_port'] if instalacion['x_studio_service_port'] else 'Sin Dato',
            'Plan Vigente': instalacion['x_studio_plan_id'][1] if instalacion['x_studio_plan_id'] else 'Sin Dato',
            'Caja': instalacion['x_studio_caja'] if instalacion['x_studio_caja'] else 'Sin Dato',
            'Puerto de caja': instalacion['x_studio_puerto_de_caja'] if instalacion['x_studio_puerto_de_caja'] else 'Sin Dato',
            'TV vigente': instalacion['x_studio_producto_adicional_id'][1] if instalacion['x_studio_producto_adicional_id'] else 'Sin Dato',
            'Mac NOC': instalacion['x_studio_mac_noc'] if instalacion['x_studio_mac_noc'] else 'Sin Dato', 
            'MAC TV': instalacion['x_studio_mac_tv'] if instalacion['x_studio_mac_tv'] else 'Sin Dato',
            'MAC TV2': instalacion['x_studio_mac_tv_2'] if instalacion['x_studio_mac_tv_2'] else 'Sin Dato',
            'MAC TV3': instalacion['x_studio_mac_tv_3'] if instalacion['x_studio_mac_tv_3'] else 'Sin Dato',
            'MAC TV4': instalacion['x_studio_mac_tv_4'] if instalacion['x_studio_mac_tv_4'] else 'Sin Dato'
            # 'x_studio_odf_1': instalacion.get('x_studio_odf_1', [None])[1] or 'Sin Dato',
            # 'x_studio_zona_noc_id': instalacion.get('x_studio_zona_noc_id', [None])[1] or 'Sin Dato',
            # 'x_studio_vlan_id': instalacion.get('x_studio_vlan_id', [None])[1] or 'Sin Dato',
            # 'x_studio_comandos_olt': instalacion.get('x_studio_comandos_olt', ''),
            # 'x_studio_pack3': instalacion.get('x_studio_pack3', 'Sin Dato') or 'Sin Dato',
            # 'x_studio_add_mk': instalacion.get('x_studio_add_mk', 'Sin Dato') or 'Sin Dato',
            # 'x_studio_vlan_id': instalacion.get('x_studio_vlan_id', [None])[1] or 'Sin Dato',
            # # 'x_studio_ip_mkt': mkt_ip,
            # 'x_studio_olt_ip': olt_ip
        }
        return jsonify(dict_instalacion)
        # print('DATOS',dict_instalacion)

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/ultimos_ticket/<int:direccion>', methods=['GET'])
def get_ticketnoc_id(direccion):
    try:
        fields_to_read = [
            'id',
            'create_date',
            'x_studio_nro_de_ticket',
            'stage_id',
            'x_studio_tecnico_noc_id',
            'x_studio_diagnostico_noc_id',
            'x_studio_solucion_noc_id',
            'x_studio_observacion_noc',
            'x_x_studio_helpdesk_ticket_id__project_task_count'
        ]

        # Buscar los tickets por dirección
        domain_servicios = [['x_studio_partner_shipping_id', '=', direccion], ['team_id', '=', 3]]
        tickets = models.execute_kw(db, uid, password, 'helpdesk.ticket', 'search_read', [domain_servicios], {'fields': fields_to_read,'limit': 3,
            'order': 'create_date desc'})

        # Obtener todos los IDs de helpdesk relacionados
        helpdesk_ids = [ticket['id'] for ticket in tickets if 'id' in ticket]

        # Buscar tareas asociadas a los IDs de helpdesk
        domain_olt = [['x_studio_helpdesk_ticket_id', 'in', helpdesk_ids], ['project_id', '=', 3]]
        get_olt = models.execute_kw(db, uid, password, 'project.task', 'search_read', [domain_olt], {
            'fields': ['x_studio_hora_de_fin', 'x_studio_diagnostico_tecnico_id', 'x_studio_solucion_tecnica_id', 'x_studio_causo_dao', 'x_studio_observacion_tecnica', 'x_studio_helpdesk_ticket_id']
        })

        # Crear un diccionario de tickets con los datos de las tareas asociadas
        tickets_dict = {
            datos['x_studio_helpdesk_ticket_id'][0]: {
                'x_studio_hora_de_fin': datos.get('x_studio_hora_de_fin', 'Sin Dato'),
                'x_studio_diagnostico_tecnico_id': datos.get('x_studio_diagnostico_tecnico_id', 'Sin Dato'),
                'x_studio_solucion_tecnica_id': datos.get('x_studio_solucion_tecnica_id', 'Sin Dato'),
                'x_studio_causo_dao': datos.get('x_studio_causo_dao', 'Sin Dato'),
                'x_studio_observacion_tecnica': datos.get('x_studio_observacion_tecnica', 'Sin Dato')
            }
            for datos in get_olt if datos.get('x_studio_helpdesk_ticket_id')
        }
        # Depuración: Mostrar el contenido del diccionario tickets_dict
        # print('tickets_dict:', tickets_dict)
        list_detalle = []
        if tickets:
            for ticket in tickets:
                # Obtener datos de la tarea asociada si existe
                ticket_id = ticket['id']
                ticket_info = tickets_dict.get(ticket_id, {
                    'x_studio_hora_de_fin': 'Sin Dato',
                    'x_studio_diagnostico_tecnico_id': 'Sin Dato',
                    'x_studio_solucion_tecnica_id': 'Sin Dato',
                    'x_studio_causo_dao': 'Sin Dato',
                    'x_studio_observacion_tecnica': 'Sin Dato'
                })
                dict_instalacion = {
                    'Creado el:': ticket.get('create_date', 'Sin Dato'),
                    'Nro de Ticket': ticket.get('x_studio_nro_de_ticket', 'Sin Dato'),
                    'Etapa': ticket.get('stage_id', [None])[1] if len(ticket.get('stage_id', [])) > 1 else 'Sin Dato',
                    'Tecnico NOC': ticket.get('x_studio_tecnico_noc_id', [None])[1] if len(ticket.get('x_studio_tecnico_noc_id', [])) > 1 else 'Sin Dato',
                    'Diagnostico NOC': ticket.get('x_studio_diagnostico_noc_id', [None])[1] if len(ticket.get('x_studio_diagnostico_noc_id', [])) > 1 else 'Sin Dato',
                    'Solución NOC': ticket.get('x_studio_solucion_noc_id', [None])[1] if len(ticket.get('x_studio_solucion_noc_id', [])) > 1 else 'Sin Dato',
                    'Observacion NOC': ticket.get('x_studio_observacion_noc', 'Sin Dato'),
                    'Hora de fin': ticket_info['x_studio_hora_de_fin'] or 'Sin Dato',
                    'Diagnostico Tecnico': ticket_info['x_studio_diagnostico_tecnico_id'][1] if isinstance(ticket_info['x_studio_diagnostico_tecnico_id'], list) and len(ticket_info['x_studio_diagnostico_tecnico_id']) > 1 else ticket_info['x_studio_diagnostico_tecnico_id'] or 'Sin Dato',
                    'Solucion Tecnico': ticket_info['x_studio_solucion_tecnica_id'][1] if isinstance(ticket_info['x_studio_solucion_tecnica_id'], list) and len(ticket_info['x_studio_solucion_tecnica_id']) > 1 else ticket_info['x_studio_solucion_tecnica_id'] or 'Sin Dato',
                    'Causa Daño': ticket_info['x_studio_causo_dao'] or 'Sin Dato',
                    'Observacion': ticket_info['x_studio_observacion_tecnica'] or 'Sin Dato',
                    'Cantidad de Visitas': ticket.get('x_x_studio_helpdesk_ticket_id__project_task_count', 'Sin Dato')
                }
                list_detalle.append(dict_instalacion)
                # print(dict_insktalacion)
            response_data = {
                'data': list_detalle
            }
        else:
            response_data = {
                'message': 'No existen tickets',
            }
        return jsonify(response_data)
    except KeyError as e:
        return jsonify({'error': f'Campo faltante: {str(e)}'}), 500
    except Exception as e:
        return jsonify({'error': f'Error interno del servidor: {str(e)}'}), 500

@app.route('/ultimas_caidas/<int:id>', methods=['GET'])
def get_caidas(id):
    try:
        # Definir los campos a leer
        fields_task = [
            'create_date',
            'x_studio_stage_id', 
            'x_studio_nro_de_documento',
            'x_studio_helpdesk_id',
            'x_studio_partner_shipping_id',
            'x_studio_plan_vigente',
            'x_producto_adicional_vigente_id'
        ]
        # Definir el dominio de búsqueda
        domain = [
            ('x_name', 'ilike', 'incidencia'),
            ('x_studio_partner_shipping_id', '=', id)
        ]

        # Buscar detalles de tickets
        get_detalle = models.execute_kw(db, uid, password, 'x_detalle_de_ticket', 'search_read', [domain], {'fields': fields_task,'limit': 3,  # Limitar a 3 registros
        'order': 'create_date desc'})  # Ordenar por fecha de creación, de más reciente a más antiguo

        if not get_detalle:
            return jsonify({'message': 'No existen caidas'}) #,'data': None

        # Obtener todos los IDs de helpdesk relacionados
        helpdesk_ids = [task['x_studio_helpdesk_id'][0] for task in get_detalle if 'x_studio_helpdesk_id' in task and isinstance(task['x_studio_helpdesk_id'], list)]

        # Buscar números de ticket y hora de caída asociados a los IDs de helpdesk
        domain_olt = [['id', 'in', helpdesk_ids]]
        get_olt = models.execute_kw(db, uid, password, 'helpdesk.ticket', 'search_read', [domain_olt], {
            'fields': ['x_studio_nro_de_ticket', 'x_studio_hora_de_caida', 'name']
        })

        # Crear un diccionario de tickets con su número de ticket y hora de caída
        tickets_dict = {
            ticket['id']: {
                'x_studio_nro_de_ticket': ticket.get('x_studio_nro_de_ticket', 'Sin Dato'),
                'x_studio_hora_de_caida': ticket.get('x_studio_hora_de_caida', 'Sin Dato'),
                'name': ticket.get('name', 'Sin Dato')
            }
            for ticket in get_olt
        }

        list_detalle = []

        for task in get_detalle:
            # Obtener el número de ticket desde el diccionario
            ticket_info = tickets_dict.get(task['x_studio_helpdesk_id'][0], {})
            ticket_number = ticket_info.get('x_studio_nro_de_ticket', 'Sin Dato')
            time_caida = ticket_info.get('x_studio_hora_de_caida', 'Sin Dato')
            asunto = ticket_info.get('name', 'Sin Dato')

            dict_detalle = {
                'Creado el': task['create_date'] if task['create_date'] else 'Sin Dato',
                'Etapa': task['x_studio_stage_id'] if task['x_studio_stage_id'] else 'Sin Dato',
                'DNI/RUC': task['x_studio_nro_de_documento'] if task['x_studio_nro_de_documento'] else 'Sin Dato',
                # 'Codigo de Caida': helpdesk_id_number,
                'Asunto': asunto,
                'Nro TICKET': ticket_number,
                'Hora de Caida': time_caida or 'Sin Dato',
                'Cliente - Dirección': task['x_studio_partner_shipping_id'][1] if task['x_studio_partner_shipping_id'] else 'Sin Dato',
                # 'Plan Vigente': task['x_studio_plan_vigente'][1] if task['x_studio_plan_vigente'] else 'Sin Dato',
                # 'TV Vigente': task['x_producto_adicional_vigente_id'][1] if task['x_producto_adicional_vigente_id'] else 'Sin Dato'
            }
            list_detalle.append(dict_detalle)

        response_data = {
            'data': list_detalle
        }

        # Retornar la respuesta
        return jsonify(response_data)
    except Exception as e:
        error_data = {
            'message': 'Error al buscar incidencias',
            'error': str(e)
        }
        return jsonify(error_data), 500

@app.route('/visitas/<int:id>', methods=['GET'])
def get_visitas_proceso(id):
    try:
        fields_to_read = [
            'id',
            'create_date',
            'x_studio_nro_de_ticket',
            'stage_id',
            'x_studio_nro_ticket_vt',
            'x_studio_tecnico_noc_id',
            'x_studio_diagnostico_noc_id',
            'x_studio_solucion_noc_id',
            'x_studio_observacion_noc',
            'x_x_studio_helpdesk_ticket_id__project_task_count'
        ]

        # Buscar los tickets por dirección con subcount de 1
        domain_servicios = [
            ['x_studio_partner_shipping_id', '=', id],
            ['team_id', '=', 3],
            ['stage_id', '=', 5],
            ['x_x_studio_helpdesk_ticket_id__project_task_count', '=', 1]
        ]

        tickets = models.execute_kw(db, uid, password, 'helpdesk.ticket', 'search_read',
                                     [domain_servicios], {'fields': fields_to_read, 'limit': 1, 'order': 'create_date desc'})

        # Verificar si hay tickets
        if not tickets:
            return jsonify({'message': 'Cliente no tiene visita tecnica en proceso'})

        # Obtener todos los IDs de helpdesk relacionados
        helpdesk_ids = [ticket['id'] for ticket in tickets]

        # Buscar tareas asociadas a los IDs de helpdesk
        domain_olt = [['x_studio_helpdesk_ticket_id', 'in', helpdesk_ids], ['project_id', '=', 3]]
        get_olt = models.execute_kw(db, uid, password, 'project.task', 'search_read', [domain_olt], {
            'fields': ['x_studio_hora_de_fin', 'x_studio_diagnostico_tecnico_id', 'x_studio_solucion_tecnica_id',
                       'x_studio_causo_dao', 'x_studio_observacion_tecnica', 'x_studio_helpdesk_ticket_id',
                       'x_studio_fecha_planificada', 'x_studio_horario_id']
        })

        # Crear un diccionario de tickets con los datos de las tareas asociadas
        tickets_dict = {
            datos['x_studio_helpdesk_ticket_id'][0]: {
                'x_studio_diagnostico_tecnico_id': datos.get('x_studio_diagnostico_tecnico_id', 'Sin Dato'),
                'x_studio_solucion_tecnica_id': datos.get('x_studio_solucion_tecnica_id', 'Sin Dato'),
                'x_studio_causo_dao': datos.get('x_studio_causo_dao', 'Sin Dato'),
                'x_studio_observacion_tecnica': datos.get('x_studio_observacion_tecnica', 'Sin Dato'),
                'x_studio_fecha_planificada': datos.get('x_studio_fecha_planificada', 'Sin Dato'),
                'x_studio_horario_id': datos.get('x_studio_horario_id', 'Sin Dato'),
            }
            for datos in get_olt if 'x_studio_helpdesk_ticket_id' in datos
        }

        list_detalle = []
        for ticket in tickets:
            # Obtener datos de la tarea asociada si existe
            ticket_id = ticket['id']
            ticket_info = tickets_dict.get(ticket_id, {
                'x_studio_diagnostico_tecnico_id': 'Sin Dato',
                'x_studio_solucion_tecnica_id': 'Sin Dato',
                'x_studio_causo_dao': 'Sin Dato',
                'x_studio_observacion_tecnica': 'Sin Dato',
                'x_studio_fecha_planificada': 'Sin Dato',
                'x_studio_horario_id': 'Sin Dato',
            })

            dict_instalacion = {
                'Fecha Planificada': ticket_info.get('x_studio_fecha_planificada', 'Sin Dato'),
                'Horario de VISITA': ticket_info.get('x_studio_horario_id', 'Sin Dato'),
                'Nro de Ticket': ticket.get('x_studio_nro_de_ticket', 'Sin Dato'),
                'Nro de VISITA': ticket.get('x_studio_nro_ticket_vt', 'Sin Dato'),
                'Etapa': ticket.get('stage_id', [None])[1] if isinstance(ticket.get('stage_id'), list) else 'Sin Dato',
                'Tecnico NOC': ticket.get('x_studio_tecnico_noc_id', [None])[1] if isinstance(ticket.get('x_studio_tecnico_noc_id'), list) else 'Sin Dato',
                'Diagnostico NOC': ticket.get('x_studio_diagnostico_noc_id', [None])[1] if isinstance(ticket.get('x_studio_diagnostico_noc_id'), list) else 'Sin Dato',
                'Solución NOC': ticket.get('x_studio_solucion_noc_id', [None])[1] if isinstance(ticket.get('x_studio_solucion_noc_id'), list) else 'Sin Dato',
                'Observacion NOC': ticket.get('x_studio_observacion_noc', 'Sin Dato'),
                'Diagnostico Tecnico': ticket_info.get('x_studio_diagnostico_tecnico_id', 'Sin Dato'),
                'Solucion Tecnico': ticket_info.get('x_studio_solucion_tecnica_id', 'Sin Dato'),
                'Causa Daño': ticket_info.get('x_studio_causo_dao', 'Sin Dato'),
                'Observacion': ticket_info.get('x_studio_observacion_tecnica', 'Sin Dato'),
                'Cantidad de Visitas': ticket.get('x_x_studio_helpdesk_ticket_id__project_task_count', 'Sin Dato')
            }
            list_detalle.append(dict_instalacion)
        response_data = {'visitas': list_detalle}
        return jsonify(response_data)

    except KeyError as e:
        return jsonify({'error': f'Campo faltante: {str(e)}'}), 500
    except Exception as e:
        return jsonify({'error': f'Error interno del servidor: {str(e)}'}), 500

@app.route('/api/tasks/instalaciones', methods=['GET'])
def get_tasks_by_supervisors():
    try:
        try:
            limit, offset = get_pagination(default_limit=100, max_limit=300)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400

        # 1. Obtener nombres de la URL (separados por coma)
        names_param = request.args.get('nombres') 

        if not names_param:
            return jsonify({'error': 'Falta el parámetro ?nombres='}), 400

        # Crear lista limpia ['Ana', 'Juan']
        supervisor_list = names_param.split(',')

        # CAMPO DE SUPERVISOR (El que configuramos en Studio)
        CAMPO_SUPERVISOR = 'x_studio_supervisor_tecnigestor'
        # 2. DOMINIO DE BÚSQUEDA
        # Buscamos tareas donde el supervisor esté en la lista que enviamos
        # Puedes agregar aquí más filtros si quieres (ej: stage_id, project_id, etc.)
        # domain = [[f'{CAMPO_SUPERVISOR}.name', 'in', supervisor_list]]
                # Dominio con OR entre técnico (por DNI) y encargado (por username)
        # Fecha actual para la consulta
        fecha_5horas = datetime.now()
        fecha_final = fecha_5horas.strftime('%Y-%m-%d %H:%M:%S')

        domain = [
            ('stage_id', 'in', [2, 3]),
            ('project_id', '=', 1),
            ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', fecha_final),
            (f'{CAMPO_SUPERVISOR}.name', 'in', supervisor_list),
        ]
        print("domain:", domain)

        # 3. LISTA DE CAMPOS (La completa + Los que faltaban)
        fields = [
            'name', 'x_studio_nro_de_documento', 'x_studio_partner_shipping_id', 'x_studio_distrito',
            'x_studio_estado_de_validaciones', 'x_studio_observaciones_de_planificacion', 'x_studio_plan_id',
            'x_studio_vendedor_id', 'x_partner_phone', 'partner_mobile', 'x_partner_email',
            'x_studio_empleado_id', 'x_studio_horario_id', 'x_studio_tipo_de_cliente',
            'x_studio_inicio_fibra', 'x_studio_fin_fibra', 'x_studio_descuento_fibra',
            'x_studio_inicio_utp', 'x_studio_fin_utp', 'x_studio_descuento_utp',
            'x_studio_utp_tv_box', 'x_studio_subscription_id', 'x_studio_hora_inicio',
            'x_studio_noc_realizo', 'x_studio_hora_final_de_instalacion', 'x_studio_googlemaps',
            'x_code_sus', 'stage_id', 'x_studio_pendientes', 'x_promo_wifi', 'x_encargado_solucion_tec',
            'prom_sirt',
            CAMPO_SUPERVISOR, # Importante agregarlo para ver quién es el supervisor
            # --- CAMPOS QUE FALTABAN EN TU LISTA ORIGINAL ---
        ]

        # 4. EJECUTAR CONSULTA (Search_read es más rápido que search + read)
        tasks = models.execute_kw(db, uid, password,
           'project.task', 'search_read',
            [domain], 
            {
                'fields': fields, 
                'limit': limit,
                'offset': offset,
                'order': 'x_studio_fecha_planificada asc, id asc'
            }
        )

        # 5. LOGICA DE PRECIOS (PLANES)
        plan_ids = set()
        for t in tasks:
            if t.get('x_studio_plan_id'):
                plan_ids.add(t['x_studio_plan_id'][0]) # Guardamos ID del plan

        # Traemos los precios de todos los planes encontrados de una sola vez
        plan_dict = {}
        if plan_ids:
            planes_data = models.execute_kw(db, uid, password, 'product.product', 'read', 
                [list(plan_ids)], 
                {'fields': ['id', 'lst_price']}
            )
            # Creamos diccionario {id_plan: precio}
            plan_dict = {p['id']: p['lst_price'] for p in planes_data}

        # 6. PROCESAMIENTO FINAL (Rellenar datos vacíos y precios)
        for t in tasks:
            # Validar nulos y poner "Sin Dato"
            t['x_studio_codigo_bobina_ins'] = t.get('x_studio_codigo_bobina_ins') or 'Sin Dato'
            t['x_code_sus'] = t.get('x_code_sus') or 'Sin Dato'
            t['x_studio_cod_grapas'] = t.get('x_studio_cod_grapas') or 'Sin Dato'
            t['x_studio_cod_cintillos'] = t.get('x_studio_cod_cintillos') or 'Sin Dato'
            t['x_cod_roseta'] = t.get('x_cod_roseta') or 'Sin Dato'

            # Asignar Precio del Plan
            plan_info = t.get('x_studio_plan_id') # Es una tupla (id, nombre) o False
            if plan_info:
                id_plan = plan_info[0]
                t['x_studio_plan_id_lst_price'] = plan_dict.get(id_plan, 'Sin Dato')
            else:
                t['x_studio_plan_id_lst_price'] = 'Sin Dato'

        # return jsonify({
        #     'status': 'success', 
        #     'filtro_supervisores': supervisor_list,
        #     'count': len(tasks), 
        #     'data': tasks
        # })
        return jsonify(tasks)

    except Exception as e:
        # En caso de error, también es bueno devolver un JSON que el JS pueda entender o al menos imprimir
        print(f"Error en API: {str(e)}")
        return jsonify([]) # Devolvemos lista vacía en error para que no rompa el .map o .forEach del front

@app.route('/api/tasks/retiros', methods=['GET'])
def get_tasks_retiros():
    try:
        try:
            limit, offset = get_pagination(default_limit=100, max_limit=300)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        # 1. Obtener nombres de la URL
        names_param = request.args.get('nombres') 

        if not names_param:
            return jsonify({'error': 'Falta el parámetro ?nombres='}), 400

        # Crear lista limpia
        supervisor_list = names_param.split(',')

        CAMPO_SUPERVISOR = 'x_studio_supervisor_tecnigestor'

        # Fecha actual (Inicio del día 00:00:00)
        fecha_final = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        # 2. DOMINIO DE BÚSQUEDA (ID 2 = RETIROS)
        domain = [
            ('stage_id', 'in', [2, 3]),
            ('project_id', '=', 2), 
            ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', fecha_final),
            (f'{CAMPO_SUPERVISOR}.name', 'in', supervisor_list),
        ]
        print("domain retiros:", domain)
        # 3. LISTA DE CAMPOS
        fields = [
            'name', 'x_studio_nro_de_documento', 'x_studio_partner_shipping_id', 'x_studio_distrito',
            'x_studio_estado_de_validaciones', 'x_studio_observaciones_de_planificacion', 'x_studio_plan_id',
            'x_studio_vendedor_id', 'x_partner_phone', 'partner_mobile', 'x_partner_email',
            'x_studio_empleado_id', 'x_studio_horario_id', 'x_studio_tipo_de_cliente',
            'x_studio_inicio_fibra', 'x_studio_fin_fibra', 'x_studio_descuento_fibra',
            'x_studio_inicio_utp', 'x_studio_fin_utp', 'x_studio_descuento_utp',
            'x_studio_utp_tv_box', 'x_studio_subscription_id', 'x_studio_hora_inicio',
            'x_studio_noc_realizo', 'x_studio_hora_final_de_instalacion', 'x_studio_googlemaps',
            'x_code_sus', 'stage_id', 'x_studio_pendientes', 'x_promo_wifi', 'x_encargado_solucion_tec',
            # --- AGREGA ESTO AQUÍ ---
            'x_studio_adeudo_total_cliente',  
            'x_studio_n_para_visita',        # Este también lo usas en el JS, agrégalo por si acaso
            # ------------------------
            CAMPO_SUPERVISOR, 
        ]
        # 4. EJECUTAR CONSULTA
        tasks = models.execute_kw(db, uid, password,
            'project.task', 'search_read',
            [domain], 
            {
                'fields': fields, 
                'limit': limit,
                'offset': offset,
                'order': 'x_studio_fecha_planificada asc, id asc'
            }
        )
        # 5. PROCESAMIENTO FINAL (Solo rellenar datos vacíos, SIN PRECIOS)
        for t in tasks:
            t['x_studio_codigo_bobina_ins'] = t.get('x_studio_codigo_bobina_ins') or 'Sin Dato'
            t['x_code_sus'] = t.get('x_code_sus') or 'Sin Dato'
            t['x_studio_cod_grapas'] = t.get('x_studio_cod_grapas') or 'Sin Dato'
            t['x_studio_cod_cintillos'] = t.get('x_studio_cod_cintillos') or 'Sin Dato'
            t['x_cod_roseta'] = t.get('x_cod_roseta') or 'Sin Dato'
            # Nota: Ya no existe el campo 'x_studio_plan_id_lst_price' en la respuesta
        return jsonify(tasks)

    except Exception as e:
        print(f"Error en API Retiros: {str(e)}")
        return jsonify([])
    
@app.route('/api/tasks/visitas', methods=['GET'])
def get_tasks_visitas():
    try:
        try:
            limit, offset = get_pagination(default_limit=100, max_limit=300)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        # 1. Obtener nombres de la URL
        names_param = request.args.get('nombres') 

        if not names_param:
            return jsonify({'error': 'Falta el parámetro ?nombres='}), 400

        # Crear lista limpia
        supervisor_list = names_param.split(',')
        CAMPO_SUPERVISOR = 'x_studio_supervisor_tecnigestor'

        # Fecha actual para la consulta
        fecha_5horas = datetime.now()
        fecha_final = fecha_5horas.strftime('%Y-%m-%d %H:%M:%S')
        # 2. DOMINIO DE BÚSQUEDA (AQUI CAMBIAMOS AL ID 3)
        domain = [
            ('stage_id', 'in', [2, 3]),
            ('project_id', '=', 3), # <--- CAMBIO A 3 (VISITAS)
            ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', fecha_final),
            (f'{CAMPO_SUPERVISOR}.name', 'in', supervisor_list),
        ]
        print("domain visitas:", domain)
        # 3. LISTA DE CAMPOS
        fields = [
            'name', 'x_studio_nro_de_documento', 'x_studio_partner_shipping_id', 'x_studio_distrito',
            'x_studio_estado_de_validaciones', 'x_studio_observaciones_de_planificacion', 'x_studio_plan_id',
            'x_studio_vendedor_id', 'x_partner_phone', 'partner_mobile', 'x_partner_email',
            'x_studio_empleado_id', 'x_studio_horario_id', 'x_studio_tipo_de_cliente',
            'x_studio_inicio_fibra', 'x_studio_fin_fibra', 'x_studio_descuento_fibra',
            'x_studio_inicio_utp', 'x_studio_fin_utp', 'x_studio_descuento_utp',
            'x_studio_utp_tv_box', 'x_studio_subscription_id', 'x_studio_hora_inicio',
            'x_studio_noc_realizo', 'x_studio_hora_final_de_instalacion', 'x_studio_googlemaps',
            'x_code_sus', 'stage_id', 'x_studio_pendientes', 'x_promo_wifi', 'x_encargado_solucion_tec',
            CAMPO_SUPERVISOR, 
        ]
        # 4. EJECUTAR CONSULTA
        tasks = models.execute_kw(db, uid, password,
            'project.task', 'search_read',
            [domain], 
            {
                'fields': fields, 
                'limit': limit,
                'offset': offset,
                'order': 'x_studio_fecha_planificada asc, id asc'
            }
        )
        # 5. LOGICA DE PRECIOS (PLANES)
        plan_ids = set()
        for t in tasks:
            if t.get('x_studio_plan_id'):
                plan_ids.add(t['x_studio_plan_id'][0]) 

        plan_dict = {}
        if plan_ids:
            planes_data = models.execute_kw(db, uid, password, 'product.product', 'read', 
                [list(plan_ids)], 
                {'fields': ['id', 'lst_price']}
            )
            plan_dict = {p['id']: p['lst_price'] for p in planes_data}
        # 6. PROCESAMIENTO FINAL
        for t in tasks:
            t['x_studio_codigo_bobina_ins'] = t.get('x_studio_codigo_bobina_ins') or 'Sin Dato'
            t['x_code_sus'] = t.get('x_code_sus') or 'Sin Dato'
            t['x_studio_cod_grapas'] = t.get('x_studio_cod_grapas') or 'Sin Dato'
            t['x_studio_cod_cintillos'] = t.get('x_studio_cod_cintillos') or 'Sin Dato'
            t['x_cod_roseta'] = t.get('x_cod_roseta') or 'Sin Dato'

            plan_info = t.get('x_studio_plan_id') 
            if plan_info:
                id_plan = plan_info[0]
                t['x_studio_plan_id_lst_price'] = plan_dict.get(id_plan, 'Sin Dato')
            else:
                t['x_studio_plan_id_lst_price'] = 'Sin Dato'
        return jsonify(tasks)
    except Exception as e:
        print(f"Error en API Visitas: {str(e)}")
        return jsonify([])

#FUNCION DE MAPAS JEFE
@app.route('/ver/instalacionesjefe/<string:usuario>', methods=['GET'])
def get_maps_jefe(usuario):
    try:
        try:
            limit, offset = get_pagination(default_limit=200, max_limit=500)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400

        # Calcular la fecha 5 horas atrás
        fecha_5horas = datetime.now()
        fecha_final = fecha_5horas.strftime('%Y-%m-%d %H:%M:%S')
        print(fecha_final)

        # Usar el usuario proporcionado en la URL en la consulta
        x_landing_page_ids = models.execute_kw(
            db, uid, password, 'project.task', 'search',
            [[
                ('stage_id', 'in', [2, 3]),
                ('project_id', '!=', 4),
                ('tag_ids', '=', 3),
                ('x_studio_fecha_planificada', '>=', fecha_final),
                ('x_studio_empleado_id', '=', usuario)
            ]],
            {'limit': limit, 'offset': offset, 'order': 'x_studio_fecha_planificada asc, id asc'}
        )

        # Asegurarse de que x_landing_page_ids es una lista de IDs (enteros)
        if isinstance(x_landing_page_ids, list) and all(isinstance(id, int) for id in x_landing_page_ids):
            # Obtener solo los campos necesarios, incluyendo el Many2one x_studio_partner_shipping_id
            x_landing_pages = models.execute_kw(db, uid, password, 'project.task', 'read', [x_landing_page_ids], {
                'fields': [
                    'x_code_sus','x_studio_distrito','x_studio_nro_de_documento','name',
                    'x_studio_googlemaps','x_studio_horario_id','x_partner_phone',
                    'x_studio_partner_shipping_id','x_encargado_solucion_tec'  # Campo Many2one
                ]
            })
        else:
            raise ValueError("x_landing_page_ids debe ser una lista de enteros")

        # Asignar "Sin Dato" a los campos vacíos de la tarea
        for page in x_landing_pages:
            for field in ['x_code_sus', 'x_studio_googlemaps']:
                if not page.get(field):
                    page[field] = 'Sin Dato'

        return jsonify(x_landing_pages)
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500

#FUNCION DE MAPA PUPILO
@app.route('/ver/instalaciones/<string:usuario>', methods=['GET'])
def get_maps(usuario):
    try:
        try:
            limit, offset = get_pagination(default_limit=200, max_limit=500)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400

        # Calcular la fecha 5 horas atrás
        fecha_5horas = datetime.now()
        fecha_final = fecha_5horas.strftime('%Y-%m-%d %H:%M:%S')
        print(fecha_final)

        # Usar el usuario proporcionado en la URL en la consulta
        x_landing_page_ids = models.execute_kw(
            db, uid, password, 'project.task', 'search',
            [[
                ('stage_id', 'in', [2, 3]),
                ('project_id', '!=', 4),
                ('tag_ids', '=', 3),
                ('x_studio_fecha_planificada', '>=', fecha_final),
                ('x_encargado_solucion_tec.name', '=', usuario)
            ]],
            {'limit': limit, 'offset': offset, 'order': 'x_studio_fecha_planificada asc, id asc'}
        )
        # Asegurarse de que x_landing_page_ids es una lista de IDs (enteros)
        if isinstance(x_landing_page_ids, list) and all(isinstance(id, int) for id in x_landing_page_ids):
            # Obtener solo los campos necesarios, incluyendo el Many2one x_studio_partner_shipping_id
            x_landing_pages = models.execute_kw(db, uid, password, 'project.task', 'read', [x_landing_page_ids], {
                'fields': [
                    'x_code_sus','x_studio_distrito','x_studio_nro_de_documento','name',
                    'x_studio_googlemaps','x_studio_horario_id','x_partner_phone',
                    'x_studio_partner_shipping_id',  # Campo Many2one
                ]
            })
        else:
            raise ValueError("x_landing_page_ids debe ser una lista de enteros")
        # Asignar "Sin Dato" a los campos vacíos de la tarea
        for page in x_landing_pages:
            for field in ['x_code_sus', 'x_studio_googlemaps']:
                if not page.get(field):
                    page[field] = 'Sin Dato'
        return jsonify(x_landing_pages)
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500

#FUNCION PARA INICIAR ACTIVIDAD
@app.route('/inicio/<int:id>', methods=['PUT'])
def update_x_studio_hora(id):
    # Leer el valor actual de los campos x_studio_hora_inicio, x_studio_hora_final_de_instalacion y x_studio_noc_realizo
    task = models.execute_kw(db, uid, password, 'project.task', 'read', [id], {'fields': ['x_studio_hora_inicio', 'x_studio_hora_final_de_instalacion', 'x_studio_noc_realizo']})

    if not task:
        return jsonify({'id': id, 'message': 'Tarea no encontrada'}), 404

    # Verificar que no tenga hora de finalización y que no esté validada
    if task[0]['x_studio_hora_final_de_instalacion'] or task[0]['x_studio_noc_realizo'] is True:
        return jsonify({
            'id': id,
            'message': 'No se puede iniciar la tarea. La tarea ya está finalizada o ya fue validada.'
        })

    # Verificar si ya tiene hora de inicio registrada
    if task and task[0]['x_studio_hora_inicio']:
        # Si ya tiene hora de inicio registrada
        return jsonify({
            'id': id,
            'message': 'Esta actividad ya está iniciada',
            'new_time': task[0]['x_studio_hora_inicio']
        })

    data = request.get_json(silent=True) or {}
    request_time = data.get('hora') or data.get('new_time') or data.get('x_studio_hora_inicio')

    try:
        new_time_str = to_odoo_utc_datetime(request_time)
    except ValueError as e:
        return jsonify({'id': id, 'message': str(e)}), 400

    print(new_time_str)
    
    # Actualizar la hora de inicio en la base de datos
    models.execute_kw(db, uid, password, 'project.task', 'write', [[id], {
        'x_studio_hora_inicio': new_time_str
    }])

    # Retornar la respuesta con la nueva hora
    return jsonify({'id': id, 'message': 'Hora de inicio registrada', 'new_time': new_time_str})

@app.route('/revertir/<int:id>/', methods=['POST'])
def borrar_x_studio_hora_inicio(id):
    task = models.execute_kw(db, uid, password, 'project.task', 'read', [id], {
        'fields': ['x_studio_hora_inicio', 'x_studio_hora_final_de_instalacion', 'x_studio_noc_realizo']
    })

    if not task:
        return jsonify({'id': id, 'message': 'Tarea no encontrada'}), 404

    task_data = task[0]

    if task_data['x_studio_hora_final_de_instalacion'] or task_data['x_studio_noc_realizo']:     
        return jsonify({
            'id': id,
            'message': 'No se puede borrar la hora. La tarea ya está finalizada o validada.'
        }), 400

    if not task_data['x_studio_hora_inicio']:
        return jsonify({
            'id': id,
            'message': 'La tarea no tiene hora de inicio registrada.'
        }), 400

    models.execute_kw(db, uid, password, 'project.task', 'write', [[id], {
        'x_studio_hora_inicio': False
    }])

    return jsonify({'id': id, 'message': 'Hora de inicio borrada correctamente'})

#FUNCION PARA VALIDAR ACTIVIDAD
@app.route('/nocvalida/<int:id>', methods=['PUT'])
def update_x_valido_noc(id):
    # Leer el valor actual de los campos x_studio_hora_inicio y x_studio_hora_final_de_instalacion
    task = models.execute_kw(db, uid, password, 'project.task', 'read', [id], {'fields': ['x_studio_hora_inicio', 'x_studio_hora_final_de_instalacion', 'x_studio_noc_realizo']})
    
    # Verificar si la tarea tiene hora de inicio y no tiene hora de finalización
    if task and task[0]['x_studio_hora_inicio'] and not task[0]['x_studio_hora_final_de_instalacion']:
        # Verificar si el campo x_studio_noc_realizo no está marcado como True
        if not task[0]['x_studio_noc_realizo']:
            # Actualizar x_studio_noc_realizo a True para indicar que la tarea fue validada
            models.execute_kw(db, uid, password, 'project.task', 'write', [[id], {'x_studio_noc_realizo': True}])

            # Retornar respuesta con mensaje de validación
            return jsonify({'id': id, 'message': 'Validado por oficina.'})
        else:
            return jsonify({'id': id, 'message': 'Actividad ya fue validada en oficina.'})
    else:
        # Si no tiene hora de inicio o ya está finalizada, retornar mensaje de error
        return jsonify({'id': id, 'message': 'No se puede validar. La tarea debe estar iniciada y no finalizada.'})

#FUNCIONA PARA FINALIZAR ACTIVIDAD
@app.route('/finalizar/<int:id>', methods=['PUT'])
def update_x_studio_hora_fin(id): 
    # Leer el valor actual de los campos x_studio_hora_inicio, x_studio_hora_final_de_instalacion y x_studio_noc_realizo
    task = models.execute_kw(db, uid, password, 'project.task', 'read', [id], {'fields': ['x_studio_hora_inicio', 'x_studio_hora_final_de_instalacion', 'x_studio_noc_realizo']})
    
    # Verificar si tiene hora de inicio y si el campo x_studio_noc_realizo está marcado (True)
    if task and task[0]['x_studio_hora_inicio'] and task[0]['x_studio_noc_realizo'] is True:
        # Verificar si la tarea ya tiene hora de finalización
        if task[0]['x_studio_hora_final_de_instalacion']:
            return jsonify({
                'id': id,
                'message': 'Esta actividad ya está Finalizada',
                'new_time': task[0]['x_studio_hora_final_de_instalacion']
            })
        data = request.get_json(silent=True) or {}
        request_time = data.get('hora') or data.get('new_time') or data.get('x_studio_hora_final_de_instalacion')

        # Si no tiene hora de finalización, proceder a registrar la hora de finalización.
        # Odoo requiere datetime en UTC para mostrar correctamente en zona local del usuario.
        try:
            new_time_str = to_odoo_utc_datetime(request_time)
        except ValueError as e:
            return jsonify({'id': id, 'message': str(e)}), 400
        print(new_time_str)

        # Actualizar la hora de finalización en la base de datos
        models.execute_kw(db, uid, password, 'project.task', 'write', [[id], {
            'x_studio_hora_final_de_instalacion': new_time_str
        }])

        # Retornar la respuesta con la nueva hora
        return jsonify({
            'id': id,
            'message': 'Hora de fin registrada',
            'new_time': new_time_str
        })
    else:
        # Si la tarea no tiene hora de inicio o no ha sido validada, retornar mensaje de error
        return jsonify({
            'id': id,
            'message': 'No se puede finalizar. La tarea debe estar iniciada y validada por oficina.'
        })

#FUNCION PARA ACTIVIDADES GENERAL - QUITE USUARIO
@app.route('/api/instalaciones/', methods=['GET'])
def get_instalaciones_pupilo2():
    try:
        try:
            limit, offset = get_pagination(default_limit=100, max_limit=300)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400

        # Obtener el username del encabezado HTTP
        username = request.headers.get('X-Username')
        if not username:
            return jsonify({'error': 'Username no proporcionado'}), 400

        # Fecha actual para la consulta
        fecha_5horas = datetime.now()
        fecha_final = fecha_5horas.strftime('%Y-%m-%d %H:%M:%S')
        # print(f"Consulta realizada por DNI: {usuario}, Username: {username}")

        # Dominio con OR entre técnico (por DNI) y encargado (por username)
        domain = [
            ('stage_id', 'in', [2, 3]),
            ('project_id', '=', 1),
            ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', fecha_final),
            ('x_encargado_solucion_tec.name', '=', username),
           # '|',
            #     # ('x_studio_tec_id', '=', usuario),# técnico asignado (por DNI) QUITAR
            #     # ('x_encargado_solucion_tec.barcode', '=', usuario),     QUITAR    
            #     ('x_encargado_solucion_tec.name', '=', username)   # encargado (por username)
        ]
        print("domain:", domain)
        # Buscar y procesar tareas (como ya lo tenías)
        instalaciones = models.execute_kw(
            db, uid, password, 'project.task', 'search', [domain],
            {'limit': limit, 'offset': offset, 'order': 'x_studio_fecha_planificada asc, id asc'}
        )
        # Leer los datos de las tareas
        fields = [
            'name', 'x_studio_nro_de_documento', 'x_studio_partner_shipping_id', 'x_studio_distrito','x_studio_estado_de_validaciones',
            'x_studio_observaciones_de_planificacion', 'x_studio_plan_id', 'x_studio_vendedor_id', 'x_partner_phone',
            'partner_mobile', 'x_partner_email', 'x_studio_empleado_id', 'x_studio_horario_id', 'x_studio_tipo_de_cliente',
            'x_studio_inicio_fibra', 'x_studio_fin_fibra',
            'x_studio_descuento_fibra', 'x_studio_inicio_utp', 'x_studio_fin_utp', 'x_studio_descuento_utp',
            'x_studio_utp_tv_box', 'x_studio_subscription_id','x_studio_hora_inicio','x_studio_noc_realizo','x_studio_hora_final_de_instalacion',
            'x_studio_googlemaps', 'x_code_sus',
            'stage_id','x_studio_pendientes','x_promo_wifi','x_encargado_solucion_tec',
            'prom_sirt','x_studio_tipo_de_contrato'
        ]
        # Leer los datos de las tareas
        instalacion = models.execute_kw(db, uid, password, 'project.task', 'read', [instalaciones], {'fields': fields})

        # Extraer IDs de planes y tareas de proyecto para consultas agrupadas
        plan_ids = set()

        for page in instalacion:
            if page.get('x_studio_plan_id'):
                plan_ids.add(page['x_studio_plan_id'][0])  # Agregar solo el ID del plan

        # Obtener los datos de los planes en un solo paso
        plan_data = models.execute_kw(db, uid, password, 'product.product', 'read', [list(plan_ids)], {
            'fields': ['id', 'lst_price']
        })

        # Crear diccionarios para acceso rápido
        plan_dict = {plan['id']: plan['lst_price'] for plan in plan_data}

        # Reemplazar valores vacíos y agregar datos relacionados
        for page in instalacion:
            # Asignar "Sin Dato" si el campo está vacío
            page['x_studio_codigo_bobina_ins'] = page.get('x_studio_codigo_bobina_ins') or 'Sin Dato'
            page['x_code_sus'] = page.get('x_code_sus') or 'Sin Dato'
            page['x_studio_cod_grapas'] = page.get('x_studio_cod_grapas') or 'Sin Dato'
            page['x_studio_cod_cintillos'] = page.get('x_studio_cod_cintillos') or 'Sin Dato'
            page['x_cod_roseta'] = page.get('x_cod_roseta') or 'Sin Dato'

            # Obtener el lst_price del plan relacionado, si existe
            plan_id = page.get('x_studio_plan_id', [None])[0]
            page['x_studio_plan_id_lst_price'] = plan_dict.get(plan_id, 'Sin Dato')

        return jsonify(instalacion)

    except Exception as e:
        # Manejo de excepciones con un mensaje más claro
        return jsonify({'error': f'Ocurrió un error: {str(e)}'}), 500

#FUNCIONES PARA VISITAS GENERALES - QUITE USUARIO
@app.route('/api/visitas/', methods=['GET'])
def get_visitas_pupilo():
    try:
        limit, offset = get_pagination(default_limit=100, max_limit=300)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    fecha_5horas = datetime.now()
    fecha_final = fecha_5horas.strftime('%Y-%m-%d %H:%M:%S')

    # Obtener el username del encabezado HTTP
    username = request.headers.get('X-Username')
    if not username:
        return jsonify({'error': 'Username no proporcionado'}), 400

    # Buscar tareas (visitas)
    visitas = models.execute_kw(
        db, uid, password, 'project.task', 'search',
        [[
            ('stage_id','in', [2, 3]),
            ('project_id', '=', 3),
            ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', fecha_final),
            ('x_encargado_solucion_tec.name', '=', username),
        ]],
        {'limit': limit, 'offset': offset, 'order': 'x_studio_fecha_planificada asc, id asc'}
    )
    print(len(visitas)  )

    # Leer campos necesarios
    visita = models.execute_kw(db, uid, password, 'project.task', 'read', [visitas], {
        'fields': [
            'name', 'x_studio_nro_de_documento', 'x_studio_partner_shipping_id','x_studio_estado_de_validaciones',
            'x_studio_referencia', 'x_studio_domicilio_traslado', 'x_studio_distrito',
            'x_partner_phone', 'partner_mobile', 'x_partner_email',
            'x_studio_observaciones_de_planificacion', 'x_studio_n_para_visita',
            'x_studio_empleado_id', 'x_studio_horario_id', 'x_studio_nro_de_ticket_vt',
            'x_studio_tipo_de_cliente', 'x_studio_inicio_fibra_averia', 'x_studio_fin_fibra_averia',
            'x_studio_descuento_fibra_averia', 'x_studio_grado_afectacion', 'x_studio_causo_dao',
            'x_studio_observacion_tecnica', 'x_studio_bandeja', 'x_studio_cable_hdmi',
            'x_studio_caja_nap', 'x_studio_cargador', 'x_studio_conectores_rj45', 
            'x_studio_fleje', 'x_studio_manguitos', 'x_studio_vt_pilas',
            'x_studio_mufa', 'x_studio_patchcord_apc_apc_1', 'x_studio_vt_patchcord_apc_upc2',
            'x_studio_preformado_negro', 'x_studio_rosetas', 'x_studio_splitter',
            'x_studio_templadores', 'x_studio_preformado_naranja', 'x_studio_enfrentadores_vt',
            'x_studio_codigo_bobina_vis', 'x_studio_inicio_utp_averia', 'x_studio_fin_utp_averia',
            'x_studio_descuento_utp_averia', 'x_studio_vt_nro_de_hilo',
            'x_studio_dias_post_instalacion','x_studio_googlemaps', 'x_code_sus',
            'x_studio_hora_inicio','x_studio_noc_realizo','x_studio_hora_final_de_instalacion',
            'x_studio_plan_id', 'x_studio_project_task_id','stage_id','x_studio_pendientes'
        ]
    })

    # Extraer IDs de planes y tareas relacionadas
    plan_ids = set()
    project_task_ids = set()

    for page in visita:
        if page.get('x_studio_plan_id'):
            plan_ids.add(page['x_studio_plan_id'][0])

        ptid = page.get('x_studio_project_task_id')
        if ptid and isinstance(ptid, (list, tuple)) and len(ptid) > 0:
            project_task_ids.add(ptid[0])

    # Leer datos de los planes y tareas relacionadas
    plan_data = models.execute_kw(db, uid, password, 'product.product', 'read', [list(plan_ids)], {
        'fields': ['id', 'lst_price']
    })

    task_data = models.execute_kw(db, uid, password, 'project.task', 'read', [list(project_task_ids)], {
        'fields': ['id', 'x_studio_caja', 'x_studio_puerto_de_caja', 'x_studio_nro_hilo','x_studio_olt']
    })
    # print(task_data)
    # print("IDs de tareas para leer:", list(project_task_ids))
    # Crear diccionarios para acceso rápido
    plan_dict = {plan['id']: plan['lst_price'] for plan in plan_data}
    task_dict = {
        task['id']: {
            'x_studio_caja': task.get('x_studio_caja', 'Sin Dato'),
            'x_studio_puerto_de_caja': task.get('x_studio_puerto_de_caja', 'Sin Dato'),
            'x_studio_nro_hilo': task.get('x_studio_nro_hilo', 'Sin Dato'),
            'x_studio_olt': task.get('x_studio_olt', 'Sin Dato')
        } for task in task_data
        
    }
    print(task_dict)

    # Reemplazar valores vacíos y agregar datos relacionados
    for page in visita:
        page['x_studio_codigo_bobina_vis'] = page.get('x_studio_codigo_bobina_vis') or 'Sin Dato'

        # Agregar precio del plan
        plan_id = page.get('x_studio_plan_id')
        plan_id = plan_id[0] if isinstance(plan_id, (list, tuple)) else None
        page['x_studio_plan_id_lst_price'] = plan_dict.get(plan_id, 'Sin Dato')

        # Agregar múltiples visitas relacionadas
        ptid_list = page.get('x_studio_project_task_id') or []
        if not isinstance(ptid_list, list):
            ptid_list = [ptid_list]

        related_visitas = []
        for pid in ptid_list:
            if isinstance(pid, (list, tuple)):
                pid = pid[0]
            task_info = task_dict.get(pid)
            if task_info:
                related_visitas.append(task_info)

        page['visitas_relacionadas'] = related_visitas if related_visitas else 'Sin Dato'
    return jsonify(visita)

#FUNCIONES PARA RETIROS GENERALES - QUITE USUARIO
@app.route('/api/retiros/', methods=['GET'])
def get_x_landing_page_4():
    try:
        limit, offset = get_pagination(default_limit=100, max_limit=300)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    fecha_5horas = datetime.now()
    fecha_final = fecha_5horas.strftime('%Y-%m-%d %H:%M:%S')

    # Obtener el username del encabezado HTTP
    username = request.headers.get('X-Username')
    if not username:
        return jsonify({'error': 'Username no proporcionado'}), 400

    x_landing_page_ids = models.execute_kw(
        db, uid, password, 'project.task', 'search',
        [[
            ('stage_id', 'in', [2, 3]),
            ('project_id', '=', 2),
            ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', fecha_final),
            ('x_encargado_solucion_tec.name', '=', username)
        ]],
        {'limit': limit, 'offset': offset, 'order': 'x_studio_fecha_planificada asc, id asc'}
    )
    x_landing_pages = models.execute_kw(db, uid, password, 'project.task', 'read', [x_landing_page_ids], {'fields': ['name','x_studio_nro_de_documento','x_studio_estado_de_validaciones',
                                                                                                                        'x_studio_partner_shipping_id','x_studio_distrito',
                                                                                                                        'x_partner_phone','partner_mobile','x_partner_email',
                                                                                                                        'x_studio_n_para_visita','x_studio_adeudo_total_cliente',
                                                                                                                        'x_studio_plan_id','x_studio_empleado_id','x_studio_hora_inicio','x_studio_noc_realizo','x_studio_hora_final_de_instalacion',
                                                                                                                        'x_studio_horario_id','x_studio_observaciones_de_planificacion',
                                                                                                                        'x_studio_inicio_fibra','x_studio_fin_fibra','x_studio_descuento_fibra',
                                                                                                                        'x_studio_googlemaps','stage_id','x_studio_pendientes']})
    return jsonify(x_landing_pages)

@app.route('/api/pupilos/<string:username>', methods=['GET'])
def get_tecnicos_by_username(username):
    list_tecnico = []
    fields_tecnico = ['name', 'id', 'parent_id']
    # Buscar empleados cuyo parent_id sea igual al username recibido,
    # excluyendo perfiles marcados como vendedor.
    domain = [
        ('parent_id.name', '=', username),
        ('x_studio_vendedor', '!=', True)
    ]
    pupilos = models.execute_kw(db, uid, password, 'hr.employee', 'search_read', [domain], {'fields': fields_tecnico})

    if not pupilos:
        return jsonify({'error': 'No se encontraron pupilos para ese parent_id'}), 404

    for tecnico in pupilos:
        dict_tecnico = {
            'name': tecnico['name'],
            'id': tecnico['id']
        }
        list_tecnico.append(dict_tecnico)
    return jsonify(list_tecnico)

#FUNCION PARA ASIGNAR TECNICOS
@app.route('/api/gestor/<string:usuario>', methods=['GET'])
def get_asignaciones2(usuario):
    try:
        # Validar que el usuario no esté vacío
        usuario = (usuario or '').strip()
        if not usuario:
            return jsonify({'error': 'Usuario no proporcionado'}), 400
        # Obtener la fecha actual y formatearla
        fecha_5horas = datetime.now()
        fecha_final = fecha_5horas.strftime('%Y-%m-%d %H:%M:%S')
        # Imprimir la fecha para depuración
        print(f"Fecha de consulta: {fecha_final}")
        # Consultar tareas por diferentes identificadores del técnico/encargado.
        # Esto evita perder resultados cuando llega username (ej: con "ñ") en vez de DNI/código.
        domain = [
            ('stage_id', 'in', [2, 3]),
            ('project_id', '!=', 4),
            ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', '2025-08-02'),
            '|', '|',
            ('x_studio_tec_id', '=', usuario),
            ('x_encargado_solucion_tec.barcode', '=', usuario),
            ('x_encargado_solucion_tec.name', '=', usuario)
        ]
        instalaciones = models.execute_kw(db, uid, password, 'project.task', 'search', [domain])
        # Leer los datos de las tareas
        fields = [
            'name', 'x_studio_nro_de_documento', 'x_studio_partner_shipping_id', 'x_studio_distrito',
            'x_studio_observaciones_de_planificacion', 'x_studio_plan_id', 'x_studio_vendedor_id', 'x_partner_phone',
            'partner_mobile', 'x_partner_email', 'x_studio_empleado_id', 'x_studio_horario_id', 'x_studio_tipo_de_cliente',
            'x_studio_inicio_fibra', 'x_studio_fin_fibra',
            'x_studio_descuento_fibra', 'x_studio_inicio_utp', 'x_studio_fin_utp', 'x_studio_descuento_utp',
            'x_studio_utp_tv_box', 'x_studio_subscription_id','x_studio_hora_inicio','x_studio_noc_realizo','x_studio_hora_final_de_instalacion',
            'x_studio_googlemaps', 'x_code_sus',
            'stage_id','x_studio_pendientes','x_promo_wifi','x_encargado_solucion_tec'
        ]
        # Leer los datos de las tareas
        instalacion = models.execute_kw(db, uid, password, 'project.task', 'read', [instalaciones], {'fields': fields})

        return jsonify(instalacion)

    except Exception as e:
        # Manejo de excepciones con un mensaje más claro
        return jsonify({'error': f'Ocurrió un error: {str(e)}'}), 500

#FUNCIONAR PARA EDITAR EL ENCARGADO DE ACTIVIDAD
@app.route('/api/actualizar_tecnicos_masivo', methods=['POST'])
def actualizar_tecnicos_masivo():
    try:
        cambios = request.get_json()
        if not cambios or not isinstance(cambios, list):
            return jsonify({'error': 'Formato de datos inválido'}), 400

        actualizados = 0
        errores = []
        # Agrupar por tecnico_id para reducir RPC write (batch write por técnico).
        grouped_ids = {}
        for cambio in cambios:
            try:
                record_id = int(cambio.get('id'))
                tecnico_id = int(cambio.get('tecnico_id'))
            except (TypeError, ValueError):
                errores.append({'id': cambio.get('id'), 'error': 'Datos incompletos o inválidos'})
                continue

            grouped_ids.setdefault(tecnico_id, []).append(record_id)

        for tecnico_id, record_ids in grouped_ids.items():
            try:
                if not record_ids:
                    continue
                models.execute_kw(
                    db, uid, password,
                    'project.task', 'write',
                    [record_ids, {'x_encargado_solucion_tec': tecnico_id}]
                )
                actualizados += len(record_ids)
            except Exception as e:
                for rid in record_ids:
                    errores.append({'id': rid, 'error': str(e)})

        return jsonify({
            'message': f'{actualizados} registros actualizados correctamente',
            'errores': errores
        })

    except Exception as e:
        return jsonify({'error': str(e)}), 500

#FUNCIONES PARA DESCUENTOS
@app.route('/api/instalacionesd/<string:usuario>', methods=['GET'])
def get_instalacionesd(usuario):
    try:
        # Validar que el usuario no esté vacío
        if not usuario:
            return jsonify({'error': 'Usuario no proporcionado'}), 400
        # Obtener la fecha actual
        fecha_actual = datetime.now()
        # Primer día del mes actual
        primer_dia = fecha_actual.replace(day=1).strftime('%Y-%m-%d')
        # Último día del mes actual
        ultimo_dia = fecha_actual.replace(
            day=calendar.monthrange(fecha_actual.year, fecha_actual.month)[1]
        ).strftime('%Y-%m-%d')
        # Consultar las tareas que coincidan con los criterios del usuario
        # es para filtrar 
        domain = [
            ('stage_id', 'in', [4]),
            ('project_id', '=', 1),
            # ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', primer_dia),
            ('x_studio_fecha_planificada', '<=', ultimo_dia),
            ('x_studio_tec_id', '=', usuario),
            ('x_studio_descuento_alta','!=',False)
        ]
        instalaciones = models.execute_kw(db, uid, password, 'project.task', 'search', [domain])
        if not instalaciones:
            return jsonify([]),200
        # Leer los datos de las tareas
        fields = [
            'x_studio_fecha_planificada',
            'x_studio_nro_de_documento',
            'x_studio_jefe_de_cuadrilla_alta', 
            'x_studio_modalidad_de_jefe_alta', 
            'x_studio_descuento_alta',
            'x_studio_monto_alta',
            'x_studio_descuento_alta_2',
            'x_studio_monto_alta_2',
            'x_studio_descuento_alta_3',
            'x_studio_monto_alta_3',
            'x_studio_monto_total_alta',
        ]
        # Leer los datos de las tareas
        instalacion = models.execute_kw(db, uid, password, 'project.task', 'read', [instalaciones], {'fields': fields})
        return jsonify(instalacion)

    except Exception as e:
        print(f"Error en get_instalacionesd para usuario {usuario}: {str(e)}")
        # Manejo de excepciones con un mensaje más claro
        return jsonify({'error': f'Ocurrió un error: {str(e)}'}), 500

@app.route('/api/visitasd/<string:usuario>', methods=['GET'])
def get_visitasd(usuario):
    try:
        # Validar que el usuario no esté vacío
        if not usuario:
            return jsonify({'error': 'Usuario no proporcionado'}), 400
        # Obtener la fecha actual y formatearla
        fecha_actual = datetime.now()
        # Primer día del mes actual
        primer_dia = fecha_actual.replace(day=1).strftime('%Y-%m-%d')
        # Último día del mes actual
        ultimo_dia = fecha_actual.replace(
            day=calendar.monthrange(fecha_actual.year, fecha_actual.month)[1]
        ).strftime('%Y-%m-%d')
        # mostrando la fecha
        # Imprimir las fechas para depuración
        print(f"Primer día del mes: {primer_dia}")
        print(f"Último día del mes: {ultimo_dia}")
        # Consultar las tareas que coincidan con los criterios del usuario
        # es para filtrar 
        domain = [
            ('stage_id', 'in', [4]),
            ('project_id', '=', 3),
            # ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', primer_dia),
            ('x_studio_fecha_planificada', '<=', ultimo_dia),
            ('x_studio_tec_id', '=', usuario),
            ('x_studio_descuento_avera','!=',False)
        ]
        instalaciones = models.execute_kw(db, uid, password, 'project.task', 'search', [domain])
        if not instalaciones:
            return jsonify([]),200
        # Leer los datos de las tareas
        fields = [
            'x_studio_fecha_planificada',
            'x_studio_nro_de_documento',
            'x_studio_jefe_de_cuadrilla_avera', 
            'x_studio_modalidad_de_jefe_avera', 
            'x_studio_tcnico_autor_avera',
            'x_studio_descuento_avera',
            'x_studio_monto_avera',
            'x_studio_descuento_avera_2',
            'x_studio_monto_avera_2',
            'x_studio_descuento_avera_3',
            'x_studio_comentario_de_descuento',
            'x_studio_monto_avera_3',
            'x_studio_total_avera',
        ]
        # Leer los datos de las tareas
        instalacion = models.execute_kw(db, uid, password, 'project.task', 'read', [instalaciones], {'fields': fields})
        return jsonify(instalacion)

    except Exception as e:
        print(f"Error en get_visitasd para usuario {usuario}: {str(e)}")
        # Manejo de excepciones con un mensaje más claro
        return jsonify({'error': f'Ocurrió un error: {str(e)}'}), 500

@app.route('/api/retirosd/<string:usuario>', methods=['GET'])
def get_retirosd(usuario):
    try:
        # Validar que el usuario no esté vacío
        if not usuario:
            return jsonify({'error': 'Usuario no proporcionado'}), 400
        # Obtener la fecha actual y formatearla
        fecha_actual = datetime.now()
        # Primer día del mes actual
        primer_dia = fecha_actual.replace(day=1).strftime('%Y-%m-%d')
        # Último día del mes actual
        ultimo_dia = fecha_actual.replace(
            day=calendar.monthrange(fecha_actual.year, fecha_actual.month)[1]
        ).strftime('%Y-%m-%d')
        # Consultar las tareas que coincidan con los criterios del usuario
        # es para filtrar 
        domain = [
            ('stage_id', 'in', [4]),
            ('project_id', '=', 2),
            # ('tag_ids', '=', 3),
            ('x_studio_fecha_planificada', '>=', primer_dia),
            ('x_studio_fecha_planificada', '<=', ultimo_dia),
            ('x_studio_tec_id', '=', usuario),
            ('x_studio_descuento_retiro_1','!=',False)
        ]
        instalaciones = models.execute_kw(db, uid, password, 'project.task', 'search', [domain])

        if not instalaciones:
            return jsonify([]),200
        # Leer los datos de las tareas
        fields = [
            'x_studio_fecha_planificada',
            'x_studio_nro_de_documento',
            'x_studio_fecha_de_equipo', 
            'x_studio_encargado_retiro_equipo', 
            'x_studio_modalidad_encargado_equipo',
            'x_studio_fecha_de_cable',
            'x_studio_encargado_retiro_cable',
            'x_studio_modalidad_encargado_cable',
            'x_studio_descuento_retiro_1',
            'x_studio_monto_retiro_1',
            'x_studio_descuento_retiro_2',
            'x_studio_monto_retiro_2',
            'x_studio_descuento_retiro_3',
            'x_studio_monto_retiro_3',
            'x_studio_total_retiro',
        ]
        # Leer los datos de las tareas
        instalacion = models.execute_kw(db, uid, password, 'project.task', 'read', [instalaciones], {'fields': fields})
        return jsonify(instalacion)

    except Exception as e:
        print(f"Error en get_retirosd para usuario {usuario}: {str(e)}")
        return jsonify({'error': f'Ocurrió un error: {str(e)}'}), 500
##FIN DE DESCUENTOS

#FUNCIONES PARA HECHOS
@app.route('/api/instalacionesh/<string:usuario>', methods=['GET'])
def get_instalacionesh(usuario):
    try:
        if not usuario:
            return jsonify({'error': 'Usuario no proporcionado'}), 400
        # Obtener fechas desde los parámetros GET
        fecha_inicio = request.args.get('fecha_inicio')
        fecha_fin = request.args.get('fecha_fin')
        # Validación mínima
        if not fecha_inicio or not fecha_fin:
            return jsonify({'error': 'Debe proporcionar fecha_inicio y fecha_fin'}), 400

        print(f"Filtrando de {fecha_inicio} a {fecha_fin} para usuario {usuario}")

        domain = [
            ('stage_id', 'in', [4]),
            ('project_id', '=', 1),
            ('x_studio_tec_id', '=', usuario),
            ('x_studio_fecha_planificada', '>=', fecha_inicio),
            ('x_studio_fecha_planificada', '<=', fecha_fin),
        ]
        instalaciones = models.execute_kw(db, uid, password, 'project.task', 'search', [domain])

        fields = [
            'stage_id',
            'name',
            'x_studio_nro_de_documento',
            'x_studio_partner_shipping_id',
            'x_studio_distrito',
            'x_code_sus',
            'x_studio_plan_id',
            'x_encargado_solucion_tec',
            'x_studio_empleado_id','payment_type_project_id',
            'x_studio_fecha_planificada',  # opcional si quieres mostrar la fecha
        ]
        instalacion = models.execute_kw(db, uid, password, 'project.task', 'read', [instalaciones], {'fields': fields})
        return jsonify(instalacion)

    except Exception as e:
        return jsonify({'error': f'Ocurrió un error: {str(e)}'}), 500
    
@app.route('/api/visitash/<string:usuario>', methods=['GET'])
def get_visitash(usuario):
    try:
        if not usuario:
            return jsonify({'error': 'Usuario no proporcionado'}), 400
        # Obtener fechas desde los parámetros GET
        fecha_inicio = request.args.get('fecha_inicio')
        fecha_fin = request.args.get('fecha_fin')
        # Validación mínima
        if not fecha_inicio or not fecha_fin:
            return jsonify({'error': 'Debe proporcionar fecha_inicio y fecha_fin'}), 400

        print(f"Filtrando de {fecha_inicio} a {fecha_fin} para usuario {usuario}")
        # Definir el dominio de búsqueda según las fechas y el usuario
        domain = [
            ('stage_id', 'in', [4]),  # Puedes ajustar este filtro si es necesario
            ('project_id', '=', 3),   # Asegúrate de que este sea el ID de proyecto adecuado para las visitas
            ('x_studio_tec_id', '=', usuario),
            ('x_studio_fecha_planificada', '>=', fecha_inicio),
            ('x_studio_fecha_planificada', '<=', fecha_fin),
        ]
        # Realizar la búsqueda de las visitas
        visitas = models.execute_kw(db, uid, password, 'project.task', 'search', [domain])
        # Campos a recuperar de las visitas
        fields = [
            'stage_id',
            'x_studio_nro_de_documento',
            'x_studio_partner_shipping_id',
            'x_studio_distrito',
            'x_code_sus',
            'x_studio_plan_id',
            'x_encargado_solucion_tec',
            'x_studio_empleado_id','payment_type_project_id',
            'x_studio_fecha_planificada',  # Si deseas mostrar la fecha de la visita
        ]
        # Leer las tareas de las visitas
        visitas_data = models.execute_kw(db, uid, password, 'project.task', 'read', [visitas], {'fields': fields})
        return jsonify(visitas_data)

    except Exception as e:
        return jsonify({'error': f'Ocurrió un error: {str(e)}'}), 500

@app.route('/api/retiroh/<string:usuario>', methods=['GET'])
def get_retiroh(usuario):
    try:
        # Validar que el usuario no esté vacío
        if not usuario:
            return jsonify({'error': 'Usuario no proporcionado'}), 400
        # Obtener fechas desde los parámetros GET
        fecha_inicio = request.args.get('fecha_inicio')
        fecha_fin = request.args.get('fecha_fin')
        # Validación mínima
        if not fecha_inicio or not fecha_fin:
            return jsonify({'error': 'Debe proporcionar fecha_inicio y fecha_fin'}), 400

        print(f"Filtrando de {fecha_inicio} a {fecha_fin} para usuario {usuario}")
        # Definir el dominio de búsqueda para los retiros
        domain = [
            ('stage_id', 'in', [4]),  # Puedes ajustar este filtro si es necesario
            ('project_id', '=', 2),   # Asegúrate de que este sea el ID de proyecto adecuado para los retiros
            ('x_studio_tec_id', '=', usuario),
            ('x_studio_fecha_planificada', '>=', fecha_inicio),
            ('x_studio_fecha_planificada', '<=', fecha_fin),
        ]
        # Realizar la búsqueda de los retiros
        retiros = models.execute_kw(db, uid, password, 'project.task', 'search', [domain])
        # Campos a recuperar de los retiros
        fields = [
            'stage_id',
            'x_studio_nro_de_documento',
            'x_studio_partner_shipping_id',
            'x_studio_distrito',
            'x_code_sus',
            'x_studio_plan_id',
            'x_encargado_solucion_tec',
            'x_studio_empleado_id','payment_type_project_id',
            'x_studio_fecha_planificada',  # Si deseas mostrar la fecha de retiro
        ]
        # Leer los datos de las tareas de retiro
        retiros_data = models.execute_kw(db, uid, password, 'project.task', 'read', [retiros], {'fields': fields})
        return jsonify(retiros_data)

    except Exception as e:
        return jsonify({'error': f'Ocurrió un error: {str(e)}'}), 500
##FIN DE HECHOS

#FUNCIONES ALMACEN
@app.route('/formulario_vale')
def formulario_vale():
    # Obtener el nombre de usuario desde los parámetros de la URL
    username = request.args.get('username')  # Recibe el nombre de usuario como parámetro GET

    if not username:
        return jsonify({
            'status': 'error',
            'message': 'El parámetro "username" es obligatorio.'
        }), 400  # Si no se pasa el username, devolver un error
    # Filtrar las ubicaciones para que contengan el username
    locations = models.execute_kw(db, uid, password, 'stock.location', 'search_read', [
        [['complete_name', 'ilike', username],],  # Usamos 'ilike' para buscar una coincidencia insensible a mayúsculas/minúsculas
        ['complete_name', 'id']
    ])
    # Filtrar solo aquellas ubicaciones cuyo 'complete_name' contenga 'TEC'
    tec_location_ids = [location['id'] for location in locations if 'TEC' in location['complete_name'].upper()]

    if tec_location_ids:
        print(f"Ubicaciones con 'TEC' en el nombre: {tec_location_ids}")
    else:
        print("No se encontraron ubicaciones con 'TEC' en el nombre")
    # Realizar la consulta a stock.quant para obtener productos en ubicaciones TEC con cantidad > 0
    products = models.execute_kw(db, uid, password, 'stock.quant', 'search_read', [
        [('location_id', 'in', tec_location_ids),  # Filtrar por las ubicaciones que contienen 'TEC'
         ('quantity', '>', 0)],  # Asegurarse de que la cantidad no sea cero
        ['product_id','lot_id','quantity','product_uom_id']  # Recuperamos solo el 'product_id'
    ])
    # Obtén los IDs de los productos
    product_ids = [product['product_id'][0] for product in products]  # Asumiendo que 'product_id' es una relación con ID
    # Recupera los detalles de los productos usando los IDs obtenidos
    product_details = models.execute_kw(db, uid, password, 'product.product', 'search_read', [
        [('id', 'in', product_ids),
         ('x_studio_tipo', 'in', ['Instaladores'])],  # Filtrar los productos por los IDs obtenidos
        ['name', 'id']  # Recuperamos los campos 'name' e 'id' de los productos
    ])
    # Devolver los productos y ubicaciones en formato JSON
    return jsonify({
        'products': product_details,
        'productos': products,
        'locations': locations
    })
# Ruta para obtener los lotes de un producto seleccionado
@app.route('/get_lots', methods=['GET'])
def get_lots():
    product_id = int(request.args.get('product_id'))
    username = request.args.get('username')  # Recibe el nombre de usuario como parámetro GET

    if not username:
        return jsonify({
            'status': 'error',
            'message': 'El parámetro "username" es obligatorio.'
        }), 400  # Si no se pasa el username, devolver un error

    locations = models.execute_kw(db, uid, password, 'stock.location', 'search_read', [
        [['complete_name', 'ilike', username],],  # Usamos 'ilike' para buscar una coincidencia insensible a mayúsculas/minúsculas
        ['complete_name', 'id']
    ])
    # Filtrar solo aquellas ubicaciones cuyo 'complete_name' contenga 'TEC'
    tec_location_ids = [location['id'] for location in locations if 'TEC' in location['complete_name'].upper()]
    
    if not tec_location_ids:
        return jsonify([])  # Si no hay ubicaciones con 'TEC', devolvemos una lista vacía
    # Verificar si el producto es rastreado por lotes en Odoo
    product = models.execute_kw(db, uid, password, 'product.product', 'read', [[product_id], ['tracking']])
    # Si el producto requiere trazabilidad (tracking = 'lot' o 'serial')
    if product and product[0]['tracking'] in ['lot', 'serial']:
        # Obtener los lotes asociados al producto filtrados por las ubicaciones TEC
        lots = models.execute_kw(db, uid, password, 'stock.lot', 'search_read', [
            [['product_id', '=', product_id], ['location_id', 'in', tec_location_ids]],
            ['name', 'id']
        ])
        return jsonify(lots)
    else:
        # Si el producto no usa lotes, devolver una lista vacía
        return jsonify([])

@app.route('/insta/vale/<int:id>', methods=['PUT']) 
def update_x_dato_vale(id):
    data = request.get_json()
    nuevo_valor = data.get('x_dato_vale')

    if nuevo_valor is None:
        return jsonify({'error': 'Falta el valor para x_dato_vale'}), 400
    # Construir el diccionario de campos a actualizar
    valores_actualizar = {
        'x_dato_vale': nuevo_valor,
        # Campos FIBRA
        'x_studio_inicio_fibra_averia': data.get('x_studio_inicio_fibra_averia'),
        'x_studio_fin_fibra_averia': data.get('x_studio_fin_fibra_averia'),
        'x_studio_descuento_fibra_averia': data.get('x_studio_descuento_fibra_averia'),
        # Campos UTP
        'x_studio_inicio_utp_averia': data.get('x_studio_inicio_utp_averia'),
        'x_studio_fin_utp_averia': data.get('x_studio_fin_utp_averia'),
        'x_studio_descuento_utp_averia': data.get('x_studio_descuento_utp_averia')
    }
    # Llamada a Odoo para actualizar
    models.execute_kw(
        db,
        uid,
        password,
        'project.task',
        'write',
        [[id], valores_actualizar]
    )
    return jsonify({
        'id': id,
        'message': 'Campos actualizados correctamente',
        'valores_actualizados': valores_actualizar
    })

# Ruta para procesar la creación del vale de transferencia
@app.route('/crear_vale', methods=['POST'])
def crear_vale():
    # Recibir los datos del formulario
    location_id = int(request.form['location_id'])
    location_dest_id = int(request.form['location_dest_id'])
    x_dato_vale = request.form['x_dato_vale']
    # Crear el stock.picking (vale de transferencia)
    picking_data = {
        'location_id': location_id,
        'location_dest_id': location_dest_id,
        'picking_type_id': 5,
        'x_studio_razn_de_la_transferencia': 'LIQUIDADO',
        'x_studio_persona_que_realiz_transferencia': 1108,
        'x_studio_observacin_de_transferencia':x_dato_vale,
    }
    # Crear el vale de transferencia
    picking_id = models.execute_kw(db, uid, password, 'stock.picking', 'create', [picking_data])
    # Recibir todos los productos, cantidades y lotes
    product_ids = request.form.getlist('product_id[]')
    quantities = request.form.getlist('quantity[]')
    move_ids = []
    # 1) Resolver todos los lotes una sola vez para evitar N+1.
    all_requested_lot_ids = set()
    parsed_lot_ids_by_index = {}
    for i in range(len(product_ids)):
        lot_ids_raw = request.form.getlist(f'lot_ids_{i+1}[]')
        lot_ids = [lot_id for lot_id in lot_ids_raw if lot_id.strip() and lot_id.isdigit()]
        parsed_ids = list(map(int, lot_ids))
        parsed_lot_ids_by_index[i] = parsed_ids
        all_requested_lot_ids.update(parsed_ids)

    valid_lot_ids = set()
    if all_requested_lot_ids:
        lot_data = models.execute_kw(
            db, uid, password,
            'stock.lot', 'search_read',
            [[['id', 'in', list(all_requested_lot_ids)]]],
            {'fields': ['id']}
        )
        valid_lot_ids = {lot['id'] for lot in lot_data}

    for i in range(len(product_ids)):
        product_id = int(product_ids[i])
        quantity = float(quantities[i])
        # Validar lotes pre-cargados.
        lot_ids = [lot_id for lot_id in parsed_lot_ids_by_index.get(i, []) if lot_id in valid_lot_ids]
        # Construir los datos para el movimiento de inventario
        move_data = {
            'name': 'Vale de Transferencia',
            'product_id': product_id,
            'product_uom_qty': quantity,
            'location_id': location_id,
            'location_dest_id': location_dest_id,
            'picking_id': picking_id,
            'show_details_visible': True,
        }
        try:
            # Si no hay lotes válidos, dejamos el campo de lot_ids vacío
            if not lot_ids:
                move_data['lot_ids'] = [(6, 0, [])]  # Dejar los lotes vacíos
            else:
                # Asociar los lotes encontrados con el movimiento de inventario
                move_data['lot_ids'] = [(6, 0, lot_ids)]  # Asociar lotes a la relación del movimiento
            # Crear el movimiento de inventario
            move_id = models.execute_kw(db, uid, password, 'stock.move', 'create', [move_data])
            move_ids.append(move_id)

        except Exception as e:
            continue
    # Mensaje de éxito (usar un JSON para indicar éxito)
    return jsonify({
        'status': 'success',
        'message': 'Vale de transferencia y movimientos creados exitosamente'
    })

@app.route('/api/instalacionest/<string:usuario>', methods=['GET'])
def get_instalacionest(usuario):
    try:
        # Validar que el usuario no esté vacío
        if not usuario:
            return jsonify({'error': 'Usuario no proporcionado'}), 400
        # Obtener la fecha actual y formatearla
        fecha_actual = datetime.now()
        # Primer día del mes actual
        primer_dia = fecha_actual.replace(day=1).strftime('%Y-%m-%d')
        # Último día del mes actual
        ultimo_dia = fecha_actual.replace(
            day=calendar.monthrange(fecha_actual.year, fecha_actual.month)[1]
        ).strftime('%Y-%m-%d')
        # Consultar las tareas que coincidan con los criterios del usuario
        domain = [
            ('stage_id', 'in', [4]),
            ('project_id', 'in', [1,2,3,4]),
            # ('tag_ids', '=', 3),  # Comentado para referencia futura
            ('x_studio_fecha_planificada', '>=', primer_dia),
            ('x_studio_fecha_planificada', '<=', ultimo_dia),
            ('x_studio_tec_id', '=', usuario),
            ('payment_type_project_id', '!=', False)
        ]
        # Buscar tareas
        instalaciones = models.execute_kw(db, uid, password, 'project.task', 'search', [domain])
        # Campos a obtener de cada tarea
        fields = [
            'x_studio_fecha_planificada',
            'name',
            'x_studio_nro_de_documento',
            'payment_type_project_id',
            'payment_type_price','project_id',
        ]
        # Leer los datos de las tareas
        instalacion = models.execute_kw(db, uid, password, 'project.task', 'read', [instalaciones], {'fields': fields})
        return jsonify(instalacion)

    except Exception as e:
        # traceback.print_exc()
        # Manejo de excepciones con un mensaje más claro
        return jsonify({'error': f'Ocurrió un error: {str(e)}'}), 500

@app.route("/instalaciones/<int:id>", methods=["GET", "POST"])
def instalaciones(id):
    if request.method == "GET":
        # Campos del project.task
        campos = [
            "x_studio_hora_inicio",
            "x_studio_hora_final_de_instalacion",
            "x_studio_validador_noc",
            "x_studio_validador_altas",
            "tag_ids",
            "x_studio_n_contrato_reg_tcnico",
            "x_studio_pendientes",
            "x_studio_noc_realizo",
            "x_studio_estado_de_validaciones"
        ]
        # Leer task
        result = models.execute_kw(
            db, uid, password,
            "project.task", "read",
            [[id]], {"fields": campos}
        )

        if not result:
            return jsonify({"error": "Tarea no encontrada"}), 404

        task = result[0]

        empleados_ids = execute_kw_cached(
            "hr.employee", "search",
            [[['department_id', '=', 27]]],
            ttl=60
        )

        empleados_records = execute_kw_cached(
            "hr.employee", "read",
            [empleados_ids],
            {"fields": ["id", "name"]},
            ttl=60
        )

        current_tag_ids = task.get("tag_ids") or []
        current_tags_records = []
        if current_tag_ids:
            current_tags_records = execute_kw_cached(
                "project.tags", "read",
                [current_tag_ids],
                {"fields": ["id", "name"]},
                ttl=30
            )

        estado_validacion_ids = task.get("x_studio_estado_de_validaciones") or []

        estado_validacion_records = []

        if estado_validacion_ids:
            estado_validacion_records = execute_kw_cached(
            "project.tags", "read",
            [estado_validacion_ids],
            {"fields": ["id", "name"]},
            ttl=30
        )

        # Obtener todos los tags disponibles
        all_tag_ids = execute_kw_cached(
            "project.tags", "search", [[['x_studio_area', '=', 'OPERACIONES']]]  # sin filtro, todos los tags
            ,
            ttl=120
        )

        all_tags_records = execute_kw_cached(
            "project.tags", "read",
            [all_tag_ids],
            {"fields": ["id", "name"]},
            ttl=120
        )

        # Obtener todos los tags disponibles
        validaciones_ids = execute_kw_cached(
            "project.tags", "search", [[['id', '=', 16]]]  # sin filtro, todos los tags
            ,
            ttl=120
        )

        validaciones_records = execute_kw_cached(
            "project.tags", "read",
           [validaciones_ids],
            {"fields": ["id", "name"]},
            ttl=120
        )

        # Empaquetar respuesta
        return jsonify({
            "task": {
                "x_studio_hora_inicio": task.get("x_studio_hora_inicio"),
                "x_studio_hora_final_de_instalacion": task.get("x_studio_hora_final_de_instalacion"),
                "x_studio_validador_noc": task.get("x_studio_validador_noc")[0]
                    if task.get("x_studio_validador_noc") else None,
                "x_studio_validador_altas": task.get("x_studio_validador_altas")[0]
                    if task.get("x_studio_validador_altas") else None,
                "x_studio_noc_realizo": task.get("x_studio_noc_realizo"),
                "x_studio_estado_de_validaciones": estado_validacion_records or [],
                "tag_ids": current_tags_records or [],
                "x_studio_n_contrato_reg_tcnico": task.get("x_studio_n_contrato_reg_tcnico"),
                "x_studio_pendientes": task.get("x_studio_pendientes"),
            },
            "empleados": empleados_records,
            "tag_ids": all_tags_records,
            "x_studio_estado_de_validaciones": validaciones_records,
        })

    if request.method == "POST":

        data = request.json
        vals = {}

        if "x_studio_validador_noc" in data:
            vals["x_studio_validador_noc"] = int(data["x_studio_validador_noc"]) if data["x_studio_validador_noc"] else False

        if "x_studio_validador_altas" in data:
            vals["x_studio_validador_altas"] = int(data["x_studio_validador_altas"]) if data["x_studio_validador_altas"] else False

        if "tag_ids" in data:
            vals["tag_ids"] = [(6, 0, data["tag_ids"])]

        if "x_studio_n_contrato_reg_tcnico" in data:
            vals["x_studio_n_contrato_reg_tcnico"] = data["x_studio_n_contrato_reg_tcnico"]

        if "x_studio_estado_de_validaciones" in data:
            vals["x_studio_estado_de_validaciones"] = [(6, 0, data["x_studio_estado_de_validaciones"])]

        if "x_studio_pendientes" in data:
            vals["x_studio_pendientes"] = data["x_studio_pendientes"]

        if "x_studio_noc_realizo" in data:
            vals["x_studio_noc_realizo"] = data["x_studio_noc_realizo"]

        updated = models.execute_kw(
            db, uid, password,
            "project.task", "write",
            [[id], vals]
        )

        if not updated:
            return jsonify({"error": "No se pudo actualizar"}), 500

        return jsonify({"success": True, "updated": vals})

@app.route("/retiros/<int:id>", methods=["GET", "POST"])
def retiros(id):
    if request.method == "GET":
        campos = [
            "x_studio_hora_inicio",
            "x_studio_hora_final_de_instalacion",
            "ope_validator",
            "high_validator",
            "tag_ids",
            "x_studio_tcnico_retiro_equipo",
            "x_studio_tcnico_retiro_fibra",
            "x_studio_pendientes",
            "x_encargado_solucion_tec",
        ]
        # Leer task
        result = models.execute_kw(
            db, uid, password,
            "project.task", "read",
            [[id]], {"fields": campos}
        )
        if not result:
            return jsonify({"error": "Retiro no encontrado"}), 404

        task = result[0]

        empleados_ids = execute_kw_cached(
            "hr.employee", "search",
            [[['department_id', '=', 27]]],
            ttl=60
        )
        empleados_records = execute_kw_cached(
            "hr.employee", "read",
            [empleados_ids],
            {"fields": ["id", "name"]},
            ttl=60
        )
        current_tag_ids = task.get("tag_ids") or []
        current_tags_records = []
        if current_tag_ids:
            current_tags_records = execute_kw_cached(
                "project.tags", "read",
                [current_tag_ids],
                {"fields": ["id", "name"]},
                ttl=30
            )
        all_tag_ids = execute_kw_cached(
            "project.tags", "search",
            [[['x_studio_area', '=', 'OPERACIONES']]],
            ttl=120
        )
        all_tags_records = execute_kw_cached(
            "project.tags", "read",
            [all_tag_ids],
            {"fields": ["id", "name"]},
            ttl=120
        )
        # ======================
        # Empaquetar respuesta
        # ======================
        return jsonify({
            "task": {
                "x_studio_hora_inicio": task.get("x_studio_hora_inicio"),
                "x_studio_hora_final_de_instalacion": task.get("x_studio_hora_final_de_instalacion"),
                "ope_validator": task.get("ope_validator") if task.get("ope_validator") else None,
                "high_validator": task.get("high_validator") if task.get("high_validator") else None,
                "tag_ids": current_tags_records,
                "x_studio_tcnico_retiro_equipo": task.get("x_studio_tcnico_retiro_equipo"),
                "x_studio_tcnico_retiro_fibra": task.get("x_studio_tcnico_retiro_fibra"),
                "x_studio_pendientes": task.get("x_studio_pendientes"),
                "x_encargado_solucion_tec": task.get("x_encargado_solucion_tec"),
           },
            "empleados": empleados_records,
            "tags": all_tags_records
        })

    if request.method == "POST":
        data = request.json
        vals = {}
        if "ope_validator" in data:
            vals["ope_validator"] = int(data["ope_validator"]) if data["ope_validator"] else False
        if "high_validator" in data:
            vals["high_validator"] = int(data["high_validator"]) if data["high_validator"] else False
        if "tag_ids" in data:
            vals["tag_ids"] = [(6, 0, data["tag_ids"])]
        for field in ["x_studio_tcnico_retiro_equipo", "x_studio_tcnico_retiro_fibra", "x_studio_pendientes","x_studio_noc_realizo"]:
            if field in data:
                vals[field] = data[field]
        updated = models.execute_kw(
            db, uid, password,
            "project.task", "write",
            [[id], vals]
        )

        if not updated:
            return jsonify({"error": "No se pudo actualizar"}), 500

        return jsonify({"success": True, "updated": vals})

@app.route("/visitas/<int:id>", methods=["GET", "POST"])
def visitas(id):
    if request.method == "GET":
        campos = [
            "x_studio_hora_inicio",
            "x_studio_hora_final_de_instalacion",
            "ope_validator",
            "high_validator",
            "tag_ids",
            "x_studio_diagnostico_tecnico_id",
            "x_studio_solucion_tecnica_id",
            "x_studio_marca_del_equipo_activado",
            "x_studio_marca_del_equipo_retirado",
            "x_studio_inicio_fibra_averia",
            "x_studio_fin_fibra_averia",
            "x_studio_causo_dao",
            "x_studio_pendientes",
            "x_studio_observacion_tecnica",
        ]
        # Leer task
        result = models.execute_kw(
            db, uid, password,
            "project.task", "read",
            [[id]], {"fields": campos}
        )
        if not result:
            return jsonify({"error": "Visita no encontrada"}), 404

        task = result[0]

        empleados_ids = execute_kw_cached(
            "hr.employee", "search",
            [[['department_id', '=', 27]]],
            ttl=60
        )
        empleados_records = execute_kw_cached(
            "hr.employee", "read",
            [empleados_ids],
            {"fields": ["id", "name"]},
            ttl=60
        )
        diagnosticos = execute_kw_cached(
            "x_solucion_tecnico", "search",
            [[]],
            ttl=120
        )
        diagnosticos_records = execute_kw_cached(
            "x_solucion_tecnico", "read",
            [diagnosticos],
            {"fields": ["id", "x_name"]},
            ttl=120
        )
        soluciones = execute_kw_cached(
            "x_diagnostico_tecnico", "search",
            [[]],
            ttl=120
        )
        soluciones_records = execute_kw_cached(
            "x_diagnostico_tecnico", "read",
            [soluciones],
            {"fields": ["id", "x_name"]},
            ttl=120
        )
        current_tag_ids = task.get("tag_ids") or []
        current_tags_records = []
        if current_tag_ids:
            current_tags_records = execute_kw_cached(
                "project.tags", "read",
                [current_tag_ids],
                {"fields": ["id", "name"]},
                ttl=30
            )
        all_tag_ids = execute_kw_cached(
            "project.tags", "search",
            [[['x_studio_area', '=', 'OPERACIONES']]],
            ttl=120
        )
        all_tags_records = execute_kw_cached(
            "project.tags", "read",
            [all_tag_ids],
            {"fields": ["id", "name"]},
            ttl=120
        )
        # ======================
        # Empaquetar respuesta
        # ======================
        return jsonify({
            "task": {
                "x_studio_hora_inicio": task.get("x_studio_hora_inicio"),
                "x_studio_hora_final_de_instalacion": task.get("x_studio_hora_final_de_instalacion"),
                "ope_validator": task.get("ope_validator")[0] if task.get("ope_validator") else None,
                "high_validator": task.get("high_validator")[0] if task.get("high_validator") else None,
                "x_studio_diagnostico_tecnico_id": task.get("x_studio_diagnostico_tecnico_id"),
                "x_studio_solucion_tecnica_id": task.get("x_studio_solucion_tecnica_id"),
                "x_studio_marca_del_equipo_activado": task.get("x_studio_marca_del_equipo_activado"),
                "x_studio_marca_del_equipo_retirado": task.get("x_studio_marca_del_equipo_retirado"),
                "x_studio_inicio_fibra_averia": task.get("x_studio_inicio_fibra_averia"),
                "x_studio_fin_fibra_averia": task.get("x_studio_fin_fibra_averia"),
                "x_studio_causo_dao": task.get("x_studio_causo_dao"),
                "x_studio_pendientes": task.get("x_studio_pendientes"),
                "x_studio_observacion_tecnica": task.get("x_studio_observacion_tecnica"),
                "tag_ids": current_tags_records,
            },
            "empleados": empleados_records,
            "tags": all_tags_records,
            "diagnosticos": diagnosticos_records,
            "soluciones": soluciones_records
        })

    if request.method == "POST":
        data = request.json
        vals = {}
        if "ope_validator" in data:
            vals["ope_validator"] = int(data["ope_validator"]) if data["ope_validator"] else False
        if "high_validator" in data:
            vals["high_validator"] = int(data["high_validator"]) if data["high_validator"] else False
        if "tag_ids" in data:
            vals["tag_ids"] = [(6, 0, data["tag_ids"])]
        for field in [
            "x_studio_diagnostico_tecnico_id",
            "x_studio_solucion_tecnica_id",
            "x_studio_marca_del_equipo_activado",
            "x_studio_marca_del_equipo_retirado",
            "x_studio_inicio_fibra_averia",
            "x_studio_fin_fibra_averia",
            "x_studio_causo_dao",
            "x_studio_pendientes",
            "x_studio_observacion_tecnica",
        ]:
            if field in data:
                vals[field] = data[field]
        updated = models.execute_kw(
            db, uid, password,
            "project.task", "write",
            [[id], vals]
        )

        if not updated:
            return jsonify({"error": "No se pudo actualizar"}), 500

        return jsonify({"success": True, "updated": vals})

if __name__ == '__main__':
        app.run(debug=True ,host='0.0.0.0')