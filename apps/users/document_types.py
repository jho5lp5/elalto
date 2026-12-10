"""Códigos de tipo de documento de identidad.

DocumentType.id usa el catálogo 06 de SUNAT sin ceros ('1' DNI, '4' C.E.,
'6' RUC, '7' pasaporte). Los selects del frontend usan dos dígitos ('01', '06').
"""


def sunat_document_code(doc_code):
    """'06' -> '6'. Código tal como se guarda en DocumentType.id."""
    code = str(doc_code or '').strip()
    if code.isdigit():
        return str(int(code))
    return code


def ui_document_code(doc_code):
    """'6' -> '06'. Código tal como lo usan los selects del frontend."""
    code = str(doc_code or '').strip()
    if code.isdigit():
        return code.zfill(2)
    return code


def document_type_ids(doc_code):
    """Ambas variantes del código, para filtrar datos antiguos guardados con '06'."""
    return tuple(dict.fromkeys((sunat_document_code(doc_code), ui_document_code(doc_code))))


RUC_DOCUMENT_TYPE_IDS = document_type_ids('6')
