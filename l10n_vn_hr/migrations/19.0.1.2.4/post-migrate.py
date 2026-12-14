"""Sửa bản dịch tiếng Việt sai của hai loại hợp đồng chuẩn Odoo.

Gói tiếng Việt của Odoo dịch "Permanent" / "Temporary" theo nghĩa địa chỉ ("Địa chỉ thường trú" /
"Địa chỉ tạm trú"), nên ở mọi chỗ chọn loại hợp đồng hiện sai. Chỉ đổi khi giá trị còn đúng chữ sai đó,
để không ghi đè tên khách đã tự sửa.
"""
FIX = {
    'hr.contract_type_permanent': ('Địa chỉ thường trú', 'Không xác định thời hạn'),
    'hr.contract_type_temporary': ('Địa chỉ tạm trú', 'Xác định thời hạn'),
}


def migrate(cr, version):
    for xmlid, (wrong, right) in FIX.items():
        module, name = xmlid.split('.')
        cr.execute("""
            UPDATE hr_contract_type t
               SET name = jsonb_set(t.name, '{vi_VN}', to_jsonb(%s::text))
              FROM ir_model_data d
             WHERE d.module = %s AND d.name = %s AND d.model = 'hr.contract.type' AND d.res_id = t.id
               AND t.name->>'vi_VN' = %s
        """, (right, module, name, wrong))
