"""HTML 输出的内联样式常量。"""

DOC_CSS = """*{box-sizing:border-box;}
body{margin:0;background:#e9e9e9;color:#111;}
.doc{width:calc(100% - 32px);max-width:1100px;margin:24px auto;padding:48px 56px;background:#fff;box-shadow:0 2px 12px rgba(0,0,0,.15);font-family:"Songti SC","SimSun","STSong","Noto Serif CJK SC","Source Han Serif SC","PingFang SC","Microsoft YaHei",serif;font-size:16px;line-height:1.75;word-break:break-word;overflow-wrap:anywhere;}
.doc h1,.doc h2,.doc h3,.doc h4,.doc h5,.doc h6{font-weight:700;line-height:1.4;margin:1.1em 0 .55em;}
.doc h1{font-size:28px;text-align:center;margin-top:0;}
.doc h2{font-size:22px;}
.doc h3{font-size:19px;}
.doc h4{font-size:17px;}
.doc h5,.doc h6{font-size:16px;}
.doc p{margin:.55em 0;}
.doc img{max-width:100%;height:auto;}
.doc table{border-collapse:collapse;margin:12px 0;width:100%;font-size:14px;line-height:1.5;}
.doc td,.doc th{border:1px solid #555;padding:4px 7px;vertical-align:middle;word-break:break-word;overflow-wrap:anywhere;}
.doc td:empty::after,.doc th:empty::after{content:"\\00a0";}
.doc th{background:#f2f2f2;font-weight:600;}
.doc pre{background:#fafafa;border:1px solid #e2e2e2;border-radius:4px;padding:14px;overflow-x:auto;line-height:1.6;}
.doc code{font-family:"SFMono-Regular",Consolas,"Liberation Mono",Menlo,monospace;font-size:13px;}
.doc pre code{font-size:13px;}
.doc math{font-size:1.02em;}
.doc math[display="block"]{display:block;overflow-x:auto;overflow-y:hidden;padding:4px 0;}
.doc blockquote{margin:.8em 0;padding:.2em 1em;border-left:4px solid #ccc;color:#555;}
.doc ul,.doc ol{padding-left:1.8em;}
.doc hr{border:none;border-top:1px dashed #c8c8c8;margin:28px 0;}
"""
