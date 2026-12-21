import runpy
import sys

from app.pipedrive import field_mappings


def test_override_file_replaces_ids_and_enum_options(tmp_path, monkeypatch):
    """field_mappings_override.py in the project root replaces field ids and the enum option ids of each map"""
    (tmp_path / 'field_mappings_override.py').write_text(
        "CONTACT_PD_FIELD_MAP = {'tc2_admin_active': 'local-key'}\n"
        "COMPANY_PD_ENUM_OPTION_MAP = {'operate_as_ea': {'yes': 1}, 'new_field': {'yes': 3, 'no': 4}}\n"
        "CONTACT_PD_ENUM_OPTION_MAP = {'tc2_admin_active': {'yes': 5, 'no': 6}}\n"
    )
    monkeypatch.setattr('app.core.config.PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    monkeypatch.delitem(sys.modules, 'field_mappings_override', raising=False)

    mappings = runpy.run_path(field_mappings.__file__)

    assert mappings['CONTACT_PD_FIELD_MAP']['tc2_admin_active'] == 'local-key'
    assert mappings['COMPANY_PD_ENUM_OPTION_MAP']['operate_as_ea'] == {
        'yes': 1,
        'no': field_mappings.COMPANY_PD_ENUM_OPTION_MAP['operate_as_ea']['no'],
    }
    assert mappings['COMPANY_PD_ENUM_OPTION_MAP']['new_field'] == {'yes': 3, 'no': 4}
    assert mappings['CONTACT_PD_ENUM_OPTION_MAP']['tc2_admin_active'] == {'yes': 5, 'no': 6}
    sys.modules.pop('field_mappings_override', None)
