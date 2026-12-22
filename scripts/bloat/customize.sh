[ "$(getprop ro.product.device)" = "nevada" ] || abort "Wrong device"
case "$(getprop ro.build.display.id)" in
  W1WNS36.18-111-*|W1WN36.18-111-*|W2VQS36.*) ;;
  *) abort "Wrong firmware (expected W1WNS36/W1WN36/W2VQS36 family)";;
esac
REPLACE="
/system/product/priv-app/AmazonAppManager
/system/system_ext/priv-app/MotoInstaller
/system/product/priv-app/DishDM
"
# NOTE: 3c_devicemanagement is intentionally NOT whiteouted (needed by the Moto
# OTA chain). Add any further path you verified on your own build.
