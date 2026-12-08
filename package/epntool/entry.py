import sys

import epntool

try:
    sys.exit(epntool.main())
except KeyboardInterrupt:
    sys.exit(130)
except Exception as error:
    print(f"epntool：{error}", file=sys.stderr)
    sys.exit(1)
