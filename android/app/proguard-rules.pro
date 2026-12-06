# R8 rules for the Sidetab tablet app.
#
# Reflection/JNI audit of android/app/src (Class.forName, getDeclaredMethod,
# getDeclaredField, getMethod, kotlin.reflect, external fun, System.loadLibrary,
# Serializable, Parcelable, @JavascriptInterface, ::class.java): the only match is
# AlgorithmParameters.getParameterSpec(ECParameterSpec::class.java) in Crypto.kt,
# which names a platform class and needs no rule. The manifest components are kept by
# the AAPT-generated rules. Add a rule only with a comment naming the reflective or JNI
# use that requires it.

# RegionCodec.nativeDecode is the JNI entry of android/regions-rs.
-keepclasseswithmembernames class com.andresmarpz.sidetab.RegionCodec { native <methods>; }

# Keep crash stack traces readable in release builds.
-keepattributes SourceFile,LineNumberTable
-renamesourcefileattribute SourceFile
