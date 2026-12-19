import decimal
import json
import re
from datetime import datetime

import requests

from .format_to_dates import utc_to_local
from .models import *
from apps.users.user_helpers import get_subsidiary_by_user

GRAPHQL_URL = "https://ng.tuf4ctur4.net.pe/graphql"
FACT_PRINT_HOST = "https://ng.tuf4ctur4.net.pe"
# GRAPHQL_URL = "http://192.168.1.80:9050/graphql"

FACT_COMMODITY_PRODUCT_TEXT = (
    'TRANSPORTE DE CARGA POR CARRETERA A NIVEL REGIONAL Y NACIONAL'
)
FACT_COMMODITY_UNIT_CODE = 'ZZ'
FACT_COMMODITY_PRODUCT_CODE = '0000'
FACT_COMMODITY_SUNAT_CODE = '10000000'
FACT_COMMODITY_QTY_SUNAT = 1

tokens = {
    "20616147375": "gAAAAABqT_l8q0dToIn7AlWTMnlBn6mQlCTss1Bn_GoN1wMTUdCR-Ql-RzMcKY1Yrbacuf2nWlvTBLMDYVfSrdwzQy2Xq-cYjw==",
}

OTROS_DOC_CODE = '-'


def billing_entity_type_code(document_type_id):
    """Código de tipo de documento para la API de facturación. OTROS envía '-'."""
    code = str(document_type_id or '').strip()
    if code in (OTROS_DOC_CODE, ''):
        return OTROS_DOC_CODE
    try:
        return int(code)
    except (TypeError, ValueError):
        return code


def graphql_entity_type_literal(document_type_id):
    code = billing_entity_type_code(document_type_id)
    if isinstance(code, int):
        return str(code)
    return json.dumps(str(code))


def billing_sender_payload(order_obj):
    """Datos del remitente para boletas. Si es OTROS o no hay cliente, envía '-'."""
    client_obj = Client.objects.filter(orderaction__order=order_obj, orderaction__type='R').first()
    names = ''
    address = ''
    document_number = OTROS_DOC_CODE
    entity_type_id = OTROS_DOC_CODE

    if client_obj:
        names = str(client_obj.names or '').replace('"', "'")
        first_address = client_obj.clientaddress_set.first()
        if first_address:
            address = str(first_address).replace('"', "'")
        client_type = client_obj.clienttype_set.all().first()
        if client_type:
            document_number = (client_type.document_number or '').strip() or OTROS_DOC_CODE
            entity_type_id = getattr(client_type.document_type, 'id', OTROS_DOC_CODE) or OTROS_DOC_CODE
    else:
        order_action = (
            OrderAction.objects.filter(order=order_obj, type='R')
            .select_related('order_addressee')
            .first()
        )
        if order_action and order_action.order_addressee:
            names = str(order_action.order_addressee.names or '').replace('"', "'")

    return {
        'names': names,
        'address': address,
        'document_number': document_number,
        'entity_type_id': entity_type_id,
        'entity_type_literal': graphql_entity_type_literal(entity_type_id),
        'entity_type_code': billing_entity_type_code(entity_type_id),
    }


def _gql_escape(value):
    return str(value or '').replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ').replace('\r', '')


def _as_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def fact_sale_pdf_url(operation_id):
    if not operation_id:
        return ''
    return f'{FACT_PRINT_HOST}/operations/print/{operation_id}/'


def fact_credit_note_pdf_url(operation_id):
    if not operation_id:
        return ''
    return f'{FACT_PRINT_HOST}/operations/print_credit_note/{operation_id}/'


def _commodity_product_description(details):
    descriptions = []
    for d in details:
        desc = (getattr(d, 'description', None) or '').strip()
        if desc:
            descriptions.append(desc.upper())
    if descriptions:
        suffix = ' - '.join(dict.fromkeys(descriptions))
        return f'{FACT_COMMODITY_PRODUCT_TEXT} ({suffix})'
    return FACT_COMMODITY_PRODUCT_TEXT


def _build_single_commodity_item(sub_total, product_text):
    return {
        'index': '1',
        'codigoUnidad': FACT_COMMODITY_UNIT_CODE,
        'codigoProducto': FACT_COMMODITY_PRODUCT_CODE,
        'codigoSunat': FACT_COMMODITY_SUNAT_CODE,
        'producto': _gql_escape(product_text),
        'cantidad': FACT_COMMODITY_QTY_SUNAT,
        'precioBase': float(round(sub_total, 6)),
        'tipoIgvCodigo': '10',
    }


def _fact_sale_serial(order_bill):
    serial = (order_bill.serial or order_bill.order.serial or '').strip()
    prefix = 'F' if str(order_bill.type) == '1' else 'B'
    if serial and serial[0] in ('F', 'B'):
        return f'{serial[0]}{serial[1:]}'
    return f'{prefix}{serial[1:]}' if len(serial) > 1 else prefix + serial


def _fact_credit_note_serial(order_bill):
    sale_serial = _fact_sale_serial(order_bill)
    return sale_serial[0] + 'N01'


def _next_credit_note_correlative(cn_serial, company):
    last = OrderCreditNote.objects.filter(
        company=company, serial=cn_serial,
    ).order_by('-n_receipt').first()
    return (last.n_receipt + 1) if last else 1


def _order_credit_note_amounts(order_obj, order_details):
    if not order_details and order_obj.total:
        total = decimal.Decimal(order_obj.total)
        sub_total = total / decimal.Decimal('1.18')
        return sub_total, total
    total = decimal.Decimal('0')
    for d in order_details:
        line = d.amount if d.amount else (d.quantity or 0) * (d.price_unit or 0)
        total += decimal.Decimal(line)
    if total <= 0 and order_obj.total:
        total = decimal.Decimal(order_obj.total)
    sub_total = total / decimal.Decimal('1.18') if total else decimal.Decimal('0')
    return sub_total, total


def send_bill_commodity_fact(request, order_id):  # FACTURA DE ENCOMIENDA 4FACT
    order_obj = Order.objects.get(id=int(order_id))
    serial = order_obj.serial
    correlative = order_obj.correlative_sale
    details = OrderDetail.objects.filter(order=order_obj)
    client_obj_sender = Client.objects.filter(orderaction__order=order_obj, orderaction__type='R').first()
    client_obj_sender_name = str(client_obj_sender.names).replace('"', "'")
    client_first_address = client_obj_sender.clientaddress_set.first()
    client_first_address_address = str(client_first_address).replace('"', "'")
    client_document = client_obj_sender.clienttype_set.filter(document_type_id='06').first()
    register_date = utc_to_local(order_obj.create_at)
    formatdate = order_obj.traslate_date.strftime("%Y-%m-%d")
    hour_date = register_date.strftime("%H:%M:%S")

    items = []
    index = 1
    sub_total = 0
    total = 0
    igv_total = 0
    for d in details:
        base_total = d.quantity * d.price_unit
        base_amount = base_total / decimal.Decimal(1.1800)
        igv = base_total - base_amount
        qty = d.quantity or decimal.Decimal(0)
        precio_base_unitario = (base_amount / qty) if qty else decimal.Decimal(0)
        sub_total = sub_total + base_amount
        total = total + base_total
        igv_total = igv_total + igv

        item = {
            "index": str(index),
            "codigoUnidad": "ZZ",
            "codigoProducto": "0000",
            "codigoSunat": "10000000",
            "producto": "TRANSPORTE DE CARGA POR CARRETERA A NIVEL REGIONAL Y NACIONAL",
            "cantidad": float(d.quantity),
            "precioBase": float(round(precio_base_unitario, 6)),
            "tipoIgvCodigo": "10"
        }
        items.append(item)
        index += 1

    items_graphql = ", ".join(
        f"""{{  
               producto: "{item['producto']}", 
               cantidad: {item['cantidad']}, 
               precioBase: {item['precioBase']}, 
               codigoSunat: "{item['codigoSunat']}",
               codigoProducto: "{item['codigoProducto']}",
               codigoUnidad: "{item['codigoUnidad']}",                                            
               tipoIgvCodigo: "{item['tipoIgvCodigo']}" 
        }}"""
        for item in items
    )

    items_graphql = f"[{items_graphql}]"

    graphql_query = f"""
    mutation RegisterSale  {{
        registerSale(            
            cliente: {{
                razonSocialNombres: "{client_obj_sender_name}",
                numeroDocumento: "{client_document.document_number}",
                codigoTipoEntidad: 6,
                clienteDireccion: "{client_first_address_address}"
            }},
            venta: {{
                serie: "F{serial[1:]}",
                numero: "{int(correlative)}",
                fechaEmision: "{formatdate}",
                horaEmision: "{hour_date}",
                fechaVencimiento: "",
                monedaId: 1,                
                formaPagoId: 1,
                totalGravada: {float(sub_total)},
                totalDescuentoGlobalPorcentaje: 0,
                totalDescuentoGlobal: 0,
                totalIgv: {float(igv_total)},
                totalExonerada: 0,
                totalInafecta: 0,
                totalImporte: {float(round(total, 2))},
                totalAPagar: {float(round(total, 2))},
                tipoDocumentoCodigo: "01",
                nota: " "
            }},
            items: {items_graphql}
        ) {{
            message
            success
            operationId
        }}
    }}
    """
    # print(graphql_query)

    token = tokens.get(order_obj.company.ruc, "ID no encontrado")

    HEADERS = {
        "Content-Type": "application/json",
        "token": token
    }

    try:
        response = requests.post(GRAPHQL_URL, json={"query": graphql_query}, headers=HEADERS)
        response.raise_for_status()

        result = response.json()

        success = result.get("data", {}).get("registerSale", {}).get("success")

        if success:
            return {
                "success": success,
                "message": result.get("data", {}).get("registerSale", {}).get("message"),
                "operationId": result.get("data", {}).get("registerSale", {}).get("operationId"),
                "serie": order_obj.serial,
                "numero": order_obj.correlative_sale,
                "tipo_de_comprobante": "1",
            }
        else:
            # Maneja el caso en que la operación no fue exitosa
            return {
                "success": False,
                "message": "La operación no fue exitosa",
            }

    except requests.exceptions.RequestException as e:
        return {"error": f"Error en la solicitud: {str(e)}"}
    except ValueError:
        return {"error": "La respuesta no es un JSON válido"}


def send_receipt_commodity_fact(request, order_id):  # BOLETA DE ENCOMIENDA 4FACT
    order_obj = Order.objects.get(id=int(order_id))
    subsidiary = order_obj.subsidiary
    subsidiary_id = subsidiary.id
    # serie = subsidiary.serial
    serial = order_obj.serial
    # n_receipt = get_correlative(order_obj, 'B')
    correlative = order_obj.correlative_sale
    details = OrderDetail.objects.filter(order=order_obj)
    sender = billing_sender_payload(order_obj)
    client_first_address = sender['address']
    client_document = sender['document_number']
    register_date = utc_to_local(order_obj.create_at)
    formatdate = register_date.strftime("%Y-%m-%d")
    hour_date = register_date.strftime("%H:%M:%S")

    items = []
    index = 1
    sub_total = 0
    total = 0
    igv_total = 0
    for d in details:
        base_total = d.quantity * d.price_unit
        base_amount = base_total / decimal.Decimal(1.1800)
        igv = base_total - base_amount
        qty = d.quantity or decimal.Decimal(0)
        precio_base_unitario = (base_amount / qty) if qty else decimal.Decimal(0)
        sub_total = sub_total + base_amount
        total = total + base_total
        igv_total = igv_total + igv

        item = {
            "index": str(index),
            "codigoUnidad": "ZZ",
            "codigoProducto": "0000",
            "codigoSunat": "10000000",
            "producto": "TRANSPORTE DE CARGA POR CARRETERA A NIVEL REGIONAL Y NACIONAL",
            "cantidad": float(d.quantity),
            "precioBase": float(round(precio_base_unitario, 6)),
            "tipoIgvCodigo": "10"
        }
        items.append(item)
        index += 1

    items_graphql = ", ".join(
        f"""{{                     
                codigoUnidad: "{item['codigoUnidad']}", 
                codigoProducto: "{item['codigoProducto']}", 
                codigoSunat: "{item['codigoSunat']}", 
                producto: "{item['producto']}", 
                cantidad: {item['cantidad']}, 
                precioBase: {item['precioBase']}, 
                tipoIgvCodigo: "{item['tipoIgvCodigo']}" 
            }}"""
        for item in items
    )

    graphql_query = f"""
        mutation RegisterSale  {{
            registerSale(            
                cliente: {{
                    razonSocialNombres: "{sender['names']}",
                    numeroDocumento: "{client_document}",
                    codigoTipoEntidad: {sender['entity_type_literal']},
                    clienteDireccion: "{client_first_address}"
                }},
                venta: {{
                    serie: "B{serial[1:]}",
                    numero: "{int(correlative)}",
                    fechaEmision: "{formatdate}",
                    horaEmision: "{hour_date}",
                    fechaVencimiento: "",
                    monedaId: 1,                
                    formaPagoId: 1,
                    totalGravada: {float(sub_total)},
                    totalDescuentoGlobalPorcentaje: 0,
                    totalDescuentoGlobal: 0,
                    totalIgv: {float(igv_total)},
                    totalExonerada: 0,
                    totalInafecta: 0,
                    totalImporte: {float(round(total, 2))},
                    totalAPagar: {float(round(total, 2))},
                    tipoDocumentoCodigo: "03",
                    nota: " "
                }},
                items: {items_graphql}
            ) {{
                message
                success
                operationId
            }}
        }}
        """

    # print(graphql_query)

    token = tokens.get(order_obj.company.ruc, "ID no encontrado")

    HEADERS = {
        "Content-Type": "application/json",
        "token": token
    }

    try:
        response = requests.post(GRAPHQL_URL, json={"query": graphql_query}, headers=HEADERS)
        response.raise_for_status()

        result = response.json()

        success = result.get("data", {}).get("registerSale", {}).get("success")

        if success:
            return {
                "success": success,
                "message": result.get("data", {}).get("registerSale", {}).get("message"),
                "operationId": result.get("data", {}).get("registerSale", {}).get("operationId"),
                "serie": order_obj.serial,
                "numero": order_obj.correlative_sale,
                "tipo_de_comprobante": "2",
            }
        else:
            # Maneja el caso en que la operación no fue exitosa
            return {
                "success": False,
                "message": "La operación no fue exitosa",
            }

    except requests.exceptions.RequestException as e:
        return {"error": f"Error en la solicitud: {str(e)}"}
    except ValueError:
        return {"error": "La respuesta no es un JSON válido"}


def annul_invoice(order_id):
    order_bill_obj = OrderBill.objects.get(order_id=int(order_id))
    correlative = _as_int(order_bill_obj.n_receipt)
    serial = _fact_sale_serial(order_bill_obj)

    variables = {
        "correlative": correlative,
        "serial": serial
    }

    mutation = """
    mutation AnnulInvoice($correlative: Int!, $serial: String!) {
        annulInvoice(correlative: $correlative, serial: $serial) {
            message
            success
        }
    }
    """

    token = tokens.get(order_bill_obj.order.company.ruc, "ID no encontrado")

    HEADERS = {
        "Content-Type": "application/json",
        "token": token
    }

    # print("Enviando mutación GraphQL:")
    # print("Query:", mutation)
    # print("Variables:", variables)
    # print("Headers:", HEADERS)

    try:
        response = requests.post(
            GRAPHQL_URL,
            json={"query": mutation, "variables": variables},
            headers=HEADERS
        )
        response.raise_for_status()

        result = response.json()

        payload = result.get("data") or {}
        data = payload.get("annulInvoice") if isinstance(payload, dict) else None

        if data and data.get("success") is True:
            return {
                "success": True,
                "message": data.get("message"),
            }

        graphql_errors = result.get("errors") or []
        graphql_msg = None
        if graphql_errors and isinstance(graphql_errors[0], dict):
            graphql_msg = graphql_errors[0].get("message")

        return {
            "success": False,
            "message": (
                (data.get("message") if data else None)
                or graphql_msg
                or "No se obtuvo respuesta del servidor."
            ),
        }

    except requests.exceptions.RequestException as e:
        return {"success": False, "message": f"Error en la solicitud: {str(e)}"}
    except ValueError:
        return {"success": False, "message": "La respuesta no es un JSON válido"}


def get_sale_by_id(pk):

    HEADERS = {
        "Content-Type": "application/json",
    }

    query = """
    query GetSale($pk: ID!) {
      getSaleById(pk: $pk) {
        linkXml
        linkCdr
      }
    }
    """

    variables = {"pk": str(pk)}


    try:
        response = requests.post(
            GRAPHQL_URL,
            json={"query": query, "variables": variables},
            headers=HEADERS
        )

        # print("Response:", response.status_code)
        # print("Response Text:", response.text)

        response.raise_for_status()

        result = response.json()

        data = result.get("data", {}).get("getSaleById")

        if data:
            return {
                "success": True,
                "linkXml": data.get("linkXml"),
                "linkCdr": data.get("linkCdr"),
            }
        else:
            return {
                "success": False,
                "message": "No se encontró información para el ID proporcionado.",
            }

    except requests.RequestException as e:
        return {
            "success": False,
            "message": f"Error de red o servidor: {str(e)}"
        }


def send_credit_note_fact(order_id, details, motive, fees='', user=None):
    """Emite nota de crédito en 4FACT para una boleta o factura."""
    order_obj = Order.objects.select_related('company', 'subsidiary').get(id=int(order_id))
    order_bill = OrderBill.objects.get(order=order_obj)
    if order_bill.status != 'E':
        return {'success': False, 'message': 'El comprobante no está vigente.'}
    if order_obj.type_document not in ('B', 'F'):
        return {'success': False, 'message': 'Solo se pueden emitir notas de crédito a boletas o facturas.'}

    sender = billing_sender_payload(order_obj)
    client_names = _gql_escape(sender['names'])
    client_document = re.sub(r'\D', '', str(sender['document_number'] or '')) or OTROS_DOC_CODE
    entity_literal = sender['entity_type_literal']
    client_address = _gql_escape(sender['address'])

    cn_serial = _fact_credit_note_serial(order_bill)
    correlative = _next_credit_note_correlative(cn_serial, order_obj.company)

    order_details = list(OrderDetail.objects.filter(order=order_obj))
    sub_total, total = _order_credit_note_amounts(order_obj, order_details)
    if sub_total <= 0:
        return {'success': False, 'message': 'El comprobante no tiene importe a devolver.'}

    product_text = _commodity_product_description(order_details)
    items = [_build_single_commodity_item(sub_total, product_text)]
    items_graphql = ', '.join(
        f"""{{  
               producto: "{item['producto']}", 
               cantidad: {item['cantidad']}, 
               precioBase: {item['precioBase']}, 
               codigoSunat: "{item['codigoSunat']}",
               codigoProducto: "{item['codigoProducto']}",
               codigoUnidad: "{item['codigoUnidad']}",                                            
               tipoIgvCodigo: "{item['tipoIgvCodigo']}" 
        }}"""
        for item in items
    )
    items_graphql = f'[{items_graphql}]'
    items_credit_graphql = '[]'

    total_engraved = sub_total
    total_invoice = total
    total_igv = total_invoice - total_engraved
    formatdate = datetime.now().strftime('%Y-%m-%d')
    hour_date = datetime.now().strftime('%H:%M:%S')
    type_document_code = '01' if str(order_bill.type) == '1' else '03'
    related_serial = _fact_sale_serial(order_bill)
    related_number = str(order_bill.n_receipt)
    motive_safe = _gql_escape(motive)

    graphql_query = f"""
        mutation RegisterCreditNote  {{
            registerCreditNote(            
                client: {{
                    razonSocialNombres: "{client_names}",
                    numeroDocumento: "{client_document}",
                    codigoTipoEntidad: {entity_literal},
                    clienteDireccion: "{client_address}"
                }},
                creditNote: {{
                    serie: "{cn_serial}",
                    numero: "{correlative}",
                    fechaEmision: "{formatdate}",
                    horaEmision: "{hour_date}",
                    fechaVencimiento: "{formatdate}",
                    monedaId: 1,                
                    formaPagoId: 1,
                    totalGravada: {float(total_engraved)},
                    totalDescuentoGlobalPorcentaje: 0,
                    totalDescuentoGlobal: 0,
                    totalIgv: {float(total_igv)},
                    totalExonerada: 0,
                    totalInafecta: 0,
                    totalImporte: {float(round(total_invoice, 2))},
                    totalAPagar: {float(round(total_invoice, 2))},
                    tipoDocumentoCodigo: "07",
                    nota: "",
                    motiveCreditNote: "{motive_safe}"
                }},
                relatedDocuments: {{
                    serial: "{related_serial}"      
                    number: "{related_number}"      
                    codeTypeDocument: "{type_document_code}"      
                }},
                items: {items_graphql},
                creditPay: {items_credit_graphql}
            ) {{
                message
                error
                operationId
            }}
        }}
        """

    token = tokens.get(order_obj.company.ruc, 'ID no encontrado')
    headers = {
        'Content-Type': 'application/json',
        'token': token,
    }

    try:
        response = requests.post(GRAPHQL_URL, json={'query': graphql_query}, headers=headers)
        response.raise_for_status()
        result = response.json()
        cn_data = (result.get('data') or {}).get('registerCreditNote') or {}
        graphql_errors = result.get('errors') or []
        success = not cn_data.get('error') and not graphql_errors and bool(cn_data.get('operationId') or cn_data.get('message'))

        if success:
            operation_id = cn_data.get('operationId')
            pdf_link = fact_credit_note_pdf_url(operation_id)
            credit_note = OrderCreditNote.objects.create(
                order=order_obj,
                order_bill=order_bill,
                serial=cn_serial,
                n_receipt=int(correlative),
                motive=motive[:2] if len(motive) <= 2 else '07',
                total=round(total_invoice, 2),
                status='E',
                operation_id=_as_int(operation_id),
                sunat_enlace_pdf=pdf_link,
                user=user or order_bill.user,
                company=order_obj.company,
            )
            return {
                'success': True,
                'message': cn_data.get('message') or 'Nota de crédito emitida correctamente.',
                'operationId': operation_id,
                'serie': cn_serial,
                'numero': correlative,
                'tipo_de_comprobante': '3',
                'enlace_del_pdf': pdf_link,
                'credit_note_id': credit_note.id,
            }

        graphql_msg = None
        if graphql_errors and isinstance(graphql_errors[0], dict):
            graphql_msg = graphql_errors[0].get('message')
        return {
            'success': False,
            'message': graphql_msg or 'La operación no fue exitosa, revise la venta e informe a Sistemas',
            'error': cn_data.get('error') or graphql_msg,
        }

    except requests.exceptions.RequestException as e:
        return {'success': False, 'error': f'Error en la solicitud: {str(e)}'}
    except ValueError:
        return {'success': False, 'error': 'La respuesta no es un JSON válido'}