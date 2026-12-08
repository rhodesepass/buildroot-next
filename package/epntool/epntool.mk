################################################################################
#
# epntool
#
################################################################################

HOST_EPNTOOL_VERSION = 0.1.0
HOST_EPNTOOL_SOURCE =
HOST_EPNTOOL_DEPENDENCIES = host-python3 host-python-pip \
	host-usb_aio_handler host-dfu-util host-environment-setup host-wch-riscv-toolchain
HOST_EPNTOOL_ROOT = $(HOST_DIR)/lib/epntool

HOST_EPNTOOL_EXTRA_DOWNLOADS = \
	https://files.pythonhosted.org/packages/e8/f3/5d43ffc866b4398080452bc301ad39bacc87b608f9fa83ec55bce94b8b6d/bitarray-3.10.1-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl \
	https://files.pythonhosted.org/packages/bf/02/1a870bab76f2896d827aa4963be95e56675ffa1453e53525d13c43036edf/bitstring-4.4.0-py3-none-any.whl \
	https://files.pythonhosted.org/packages/e9/02/4e7d553a7ac4b4238b38b3c1b80d486e9d4436f8d2acbf87a0997fe3f402/cffi-2.1.1-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.whl \
	https://files.pythonhosted.org/packages/7e/d4/7ebdbd03970677812aac39c869717059dbb71a4cfc033ca6e5221787892c/click-8.1.8-py3-none-any.whl \
	https://files.pythonhosted.org/packages/c7/0b/333ddab4270c4f5b972f980adef4faa66951a4aaf646ca067af597f15563/cryptography-46.0.7-cp311-abi3-manylinux_2_34_x86_64.whl \
	https://files.pythonhosted.org/packages/76/ac/d2016cf6b3709d0e0166f45f84bc6e2d717757b5f59020ccb34de08d1b9b/esptool-5.3.1.tar.gz \
	https://files.pythonhosted.org/packages/97/78/79461288da2b13ed0a13deb65c4ad1428acb674b95278fa9abf1cefe62a2/intelhex-2.3.0-py2.py3-none-any.whl \
	https://files.pythonhosted.org/packages/b3/81/4da04ced5a082363ecfa159c010d200ecbd959ae410c10c0264a38cac0f5/markdown_it_py-4.2.0-py3-none-any.whl \
	https://files.pythonhosted.org/packages/b3/38/89ba8ad64ae25be8de66a6d463314cf1eb366222074cfda9ee839c56a4b4/mdurl-0.1.2-py3-none-any.whl \
	https://files.pythonhosted.org/packages/63/34/ba1c580383c9eada3711951fef0795c80b829a078d72188184bcab9dd527/packaging-26.3-py3-none-any.whl \
	https://files.pythonhosted.org/packages/70/7a/be4bd8bcbb24ea475856dd68159d78b03b2bb53dae369f69c9606b8888f5/pip-26.1-py3-none-any.whl \
	https://files.pythonhosted.org/packages/0c/c3/44f3fbbfa403ea2a7c779186dc20772604442dde72947e7d01069cbe98e3/pycparser-3.0-py3-none-any.whl \
	https://files.pythonhosted.org/packages/f4/7e/a72dd26f3b0f4f2bf1dd8923c85f7ceb43172af56d63c7383eb62b332364/pygments-2.20.0-py3-none-any.whl \
	https://files.pythonhosted.org/packages/07/bc/587a445451b253b285629263eb51c2d8e9bcea4fc97826266d186f96f558/pyserial-3.5-py2.py3-none-any.whl \
	https://files.pythonhosted.org/packages/88/f9/16491d7ed2a919954993e48aa941b200f38040928474c9e85ea9e64222c3/pyyaml-6.0.3-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl \
	https://files.pythonhosted.org/packages/09/19/1bb346c0e581557c88946d2bb979b2bee8992e72314cfb418b5440e383db/reedsolo-1.7.0-py3-none-any.whl \
	https://files.pythonhosted.org/packages/82/3b/64d4899d73f91ba49a8c18a8ff3f0ea8f1c1d75481760df8c68ef5235bf5/rich-15.0.0-py3-none-any.whl \
	https://files.pythonhosted.org/packages/6d/97/a87901aef6b7e7e4a34c6dd6cc17dca8594a592ef9d9dd765fca2b7facf7/rich_click-1.9.8-py3-none-any.whl \
	https://files.pythonhosted.org/packages/e1/e3/c164c88b2e5ce7b24d667b9bd83589cf4f3520d97cad01534cd3c4f55fdb/setuptools-81.0.0-py3-none-any.whl \
	https://files.pythonhosted.org/packages/e9/3b/267f19a008d13c704dc0b044138a56239272a43531ccb05464129d0fbd01/tibs-0.5.7-cp38-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl \
	https://files.pythonhosted.org/packages/87/22/b76d483683216dde3d67cba61fb2444be8d5be289bf628c13fc0fd90e5f9/wheel-0.46.3-py3-none-any.whl \
	https://files.pythonhosted.org/packages/d2/9c/839e4ff0393070396c656fa6616d0d2512f60b571c1263183e709db1c365/bleak-3.0.1-py3-none-any.whl \
	https://files.pythonhosted.org/packages/28/b8/27e6312e86408a44fe16bd28ee12dd98608b39f7e7e57884a24e8f29b573/pyusb-1.3.1-py3-none-any.whl \
	https://files.pythonhosted.org/packages/3b/a7/ec412544064624f12681113debf1a991293e9632bd0125a03a8e652d00e8/dbus_fast-5.2.0-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl
HOST_EPNTOOL_ENV = env -u PYTHONHOME -u PYTHONPATH \
	PYTHONNOUSERSITE=1 PIP_CONFIG_FILE=/dev/null PIP_NO_INDEX=1

define HOST_EPNTOOL_INSTALL_CMDS
	$(HOST_MAKE_ENV) $(HOST_EPNTOOL_ENV) $(HOST_DIR)/bin/python3 -m venv \
		--without-pip $(HOST_EPNTOOL_ROOT)/venv
	$(HOST_MAKE_ENV) $(HOST_EPNTOOL_ENV) $(HOST_DIR)/bin/python3 -m pip \
		--isolated --no-cache-dir --python $(HOST_EPNTOOL_ROOT)/venv/bin/python install \
		--no-index --find-links $(HOST_EPNTOOL_DL_DIR) --no-deps --require-hashes \
		-r $(HOST_EPNTOOL_PKGDIR)/bootstrap.lock
	$(HOST_MAKE_ENV) $(HOST_EPNTOOL_ENV) $(HOST_EPNTOOL_ROOT)/venv/bin/python -m pip \
		--isolated --no-cache-dir install --no-index --find-links $(HOST_EPNTOOL_DL_DIR) \
		--no-build-isolation --no-deps --require-hashes -r $(HOST_EPNTOOL_PKGDIR)/requirements.lock
	$(HOST_MAKE_ENV) $(HOST_EPNTOOL_ENV) $(HOST_EPNTOOL_ROOT)/venv/bin/python -m pip check
	$(INSTALL) -D -m 0644 $(HOST_EPNTOOL_PKGDIR)/epntool.py $(HOST_DIR)/lib/epntool/epntool.py
	$(INSTALL) -m 0644 $(HOST_EPNTOOL_PKGDIR)/epntool_monitor.py $(HOST_DIR)/lib/epntool/epntool_monitor.py
	$(INSTALL) -m 0644 $(HOST_EPNTOOL_PKGDIR)/epntool_device.py $(HOST_DIR)/lib/epntool/epntool_device.py
	$(INSTALL) -m 0644 $(HOST_EPNTOOL_PKGDIR)/entry.py $(HOST_DIR)/lib/epntool/entry.py
	$(INSTALL) -m 0644 $(HOST_EPNTOOL_PKGDIR)/README.md $(HOST_DIR)/lib/epntool/README.md
	mkdir -p $(HOST_DIR)/lib/epntool/flasher
	$(INSTALL) -m 0644 $(TOPDIR)/flasher/*.py $(HOST_DIR)/lib/epntool/flasher/
	$(INSTALL) -m 0644 $(TOPDIR)/flasher/wch-uopbridge.cfg $(HOST_DIR)/lib/epntool/flasher/
	$(INSTALL) -D -m 0755 $(HOST_EPNTOOL_PKGDIR)/epntool $(HOST_DIR)/bin/epntool
endef

$(eval $(host-generic-package))
