[ "$(getprop ro.product.device)" = "trona" ] || abort "Wrong device"
set_perm "$MODPATH/service.sh" 0 0 0755
