[ "$(getprop ro.product.device)" = "nevada" ] || abort "Wrong device"
case "$(getprop ro.build.display.id)" in
  W1WNS36.18-111-*) ;;
  *) abort "Wrong firmware (expected W1WNS36.18-111-*)";;
esac
set_perm "$MODPATH/service.sh" 0 0 0755
