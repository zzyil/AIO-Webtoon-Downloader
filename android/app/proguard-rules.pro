# Minification is off (app/build.gradle.kts: isMinifyEnabled = false), so this
# file is currently inert. It is NOT enough to turn R8 on: Chaquopy bridges Java
# and Python REFLECTIVELY, so R8 sees no callers for anything Python touches.
# This file keeps only the com.chaquo.python runtime; the app's own classes that
# need a rule are listed at isMinifyEnabled in app/build.gradle.kts.
-keep class com.chaquo.python.** { *; }
