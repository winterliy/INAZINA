#!/bin/sh
set -eu
cd "$(dirname "$0")"
lib="${PAPER_LIBRARIES:-../../../server/libraries}"
cp="$(find "$lib" -type f -name '*.jar' | paste -sd : -)"
mkdir -p ../../build/shop/classes
javac -encoding UTF-8 --release 25 -proc:none -classpath "$cp" -d ../../build/shop/classes ShopPlugin.java
jar cf ../../build/InazinaShop.jar plugin.yml -C ../../build/shop/classes .
