"""Shared record labels for archive lists, confirmations and Excel exports."""


def archive_record_name(kind, record):
    if kind in ('doctors', 'practice-admins'):
        return record.user.full_name
    if kind == 'plans':
        return f'{record.medicine} · {record.name}' if record.name else record.medicine
    return str(record)


def archive_record_detail(kind, record):
    if kind in ('doctors', 'practice-admins'):
        return record.user.email
    if kind == 'patients':
        return record.medical_record_number or (record.user.email if record.user_id else 'Patient record')
    if kind == 'products':
        return record.get_category_display()
    if kind == 'doses':
        return str(record.pen)
    return f'{record.default_weeks} weeks'
