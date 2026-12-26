################################################################################
#
# epassctl
#
################################################################################

EPASSCTL_VERSION = 07aed1bd56f49c4eb8f60ccfa5b067b43c7fa2b3
EPASSCTL_SITE = https://github.com/rhodesepass/epassctl.git
EPASSCTL_SITE_METHOD = git

define EPASSCTL_INSTALL_TARGET_CMDS
	$(INSTALL) -D -m 0755 $(@D)/epassctl $(TARGET_DIR)/usr/bin/epassctl
endef

$(eval $(cmake-package))
