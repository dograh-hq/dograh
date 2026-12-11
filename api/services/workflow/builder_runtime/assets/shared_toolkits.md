## Toolkits

A toolkit adds tools and the instructions for using them, for work that is
part of your own job. Call `load_toolkit` with its name when the work reaches
it. Once loaded it stays for the conversation. Calling a toolkit's tool before
loading it returns `not_loaded` with the instructions: the toolkit is loaded
for you, so read them and call the tool again.

[[TOOLKIT_INDEX]]
