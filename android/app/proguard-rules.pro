# R8 rules for the Sidetab tablet app.
#
# Reflection/JNI audit of android/app/src (Class.forName, getDeclaredMethod,
# getDeclaredField, getMethod, kotlin.reflect, external fun, System.loadLibrary,
# Serializable, Parcelable, @JavascriptInterface, ::class.java): the only match is
# AlgorithmParameters.getParameterSpec(ECParameterSpec::class.java) in Crypto.kt,
# which names a platform class and needs no rule. No keep rules are needed: the
# manifest components are kept by the AAPT-generated rules. Add a rule only with a
# comment naming the reflective or JNI use that requires it.

# Keep crash stack traces readable in release builds.
-keepattributes SourceFile,LineNumberTable
-renamesourcefileattribute SourceFile
