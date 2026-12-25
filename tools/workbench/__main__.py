import sys

if sys.argv[1:2] == ["call"]:
    from client import main
    sys.exit(main(sys.argv[2:]))

from server import main
main()
