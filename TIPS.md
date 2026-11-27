# Tips

This tips is about everything, I write here so I don't forget in the future.

## Fix the dependency hell in virtualenvs using:
```
~/odev/virtualenvs/<version_number>/bin/pip install -U --force-reinstall --no-deps \
  "odoo_upgrade @ git+https://github.com/odoo/upgrade-util@master"
```

