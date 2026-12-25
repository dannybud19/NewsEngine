Geist and Geist Mono, variable weight 100 to 900, by Vercel and basement.studio, under the SIL Open
Font License 1.1 (`OFL.txt`). They are the files of the npm package `geist` 1.10.0, cut down to Latin:

    U="U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212"
    pyftsubset Geist-Variable.woff2 --unicodes="$U" --layout-features='*' --flavor=woff2 --output-file=geist.woff2
    pyftsubset GeistMono-Variable.woff2 --unicodes="$U" --layout-features=ccmp,locl,mark,mkmk,ss09 --flavor=woff2 --output-file=geist-mono.woff2

`ss09` is the zero without a slash, which the page uses for prices.
