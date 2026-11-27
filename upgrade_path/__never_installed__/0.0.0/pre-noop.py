# Never runs (no module named __never_installed__): this file only makes odoo-bin accept the folder as an
# --upgrade-path (config._is_upgrades_path needs a <module>/<version>/(pre|post|end)-*.py), so that
# `from odoo.upgrade import local_util` finds ../local_util.py for every contract.


def migrate(cr, version):
    pass
