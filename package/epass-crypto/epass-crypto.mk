# Static mbedTLS for apk and the optional epnetwork-tls SDK library.
EPASS_CRYPTO_VERSION = 3.6.6
EPASS_CRYPTO_SITE = https://github.com/Mbed-TLS/mbedtls/releases/download/mbedtls-$(EPASS_CRYPTO_VERSION)
EPASS_CRYPTO_SOURCE = mbedtls-$(EPASS_CRYPTO_VERSION).tar.bz2
EPASS_CRYPTO_LICENSE = Apache-2.0 or GPL-2.0+
EPASS_CRYPTO_LICENSE_FILES = LICENSE
EPASS_CRYPTO_INSTALL_STAGING = YES
EPASS_CRYPTO_INSTALL_TARGET = NO
EPASS_CRYPTO_CONF_OPTS = -DENABLE_PROGRAMS=OFF -DENABLE_TESTING=OFF \
	-DUSE_STATIC_MBEDTLS_LIBRARY=ON -DUSE_SHARED_MBEDTLS_LIBRARY=OFF \
	-DMBEDTLS_FATAL_WARNINGS=OFF -DCMAKE_C_FLAGS="$(TARGET_CFLAGS) -ffunction-sections -fdata-sections"

# The SDK can have simultaneous TLS clients and servers using the PSA state.
define EPASS_CRYPTO_ENABLE_THREADS
	$(SED) 's|^//#define MBEDTLS_THREADING_C$$|#define MBEDTLS_THREADING_C|' \
		$(@D)/include/mbedtls/mbedtls_config.h
	$(SED) 's|^//#define MBEDTLS_THREADING_PTHREAD$$|#define MBEDTLS_THREADING_PTHREAD|' \
		$(@D)/include/mbedtls/mbedtls_config.h
endef
EPASS_CRYPTO_PRE_CONFIGURE_HOOKS += EPASS_CRYPTO_ENABLE_THREADS

$(eval $(cmake-package))
