[ "$(getprop ro.product.device)" = "nevada" ] || abort "Wrong device"
case "$(getprop ro.build.display.id)" in
  W1WNS36.18-111-*|W1WN36.18-111-*|W2VQS36.*) ;;
  *) abort "Wrong firmware (expected W1WNS36/W1WN36/W2VQS36 family)";;
esac
set_perm "$MODPATH/service.sh" 0 0 0755
