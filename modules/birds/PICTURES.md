# Bird pictures

The module hears birds and saves the list. It has no pictures code: your AI finds a drawing when a new bird is heard.

- `pictures/`: a starting set of 15 public domain drawings by John James Audubon (*The Birds of America*), from scans on Wikimedia Commons. `pictures.json` has the source and license of each.
- `screen/`: a screen app that shows the bird over a sky tinted by the weather. It reads the pictures from a board of yours, through a board key named `bird_pictures`.
- `recent/`: a slide for another screen with the last four birds heard. It reads the same pictures, and the log from a board key named `bird_log`.
- The board has one note per bird: the title is the bird's common name, the picture is attached, and one line says `Scientific name: Cardinalis cardinalis`. A line `Crop: 10 32 60 45` (left, top, width and height in percent) shows only that part of the picture.

A bird without a picture shows its name alone.

## The prompt

Run it once a day, or whenever you like. Your AI needs to reach the web and see pictures.

> Compare my Birds board with my Bird Pictures board, by scientific name. For each bird that was heard and has no note on Bird Pictures:
>
> 1. Find a drawing of it on Wikimedia Commons. The category "<Scientific name> (illustrations)" is a good place to look. Try Audubon's *Birds of America* first. His names are often old ones, so look at the plate and check that it shows this species. If he didn't draw it, look for another public domain drawing. No photos.
> 2. Use it only if its Commons page says public domain or CC0.
> 3. Add a note to Bird Pictures titled with the bird's common name, with a line "Scientific name: ...", then the artist, the source link and the license. Attach the picture to the note from its Commons address, 1920 pixels wide, like https://upload.wikimedia.org/wikipedia/commons/thumb/a/ac/13_Snow_Bird.jpg/1920px-13_Snow_Bird.jpg.
> 4. If the plate has captions, wide margins or other species, choose the part to show: a box about as wide as it is tall on the picture, with some room around the bird. If the plate shows several birds of this species, keep them all if they fit, otherwise the male. If you can edit pictures and also upload a file, cut that part from the 3840 pixel copy and attach it instead: it looks sharper. Otherwise add a line "Crop: left top width height", in percent of the picture's own width and height. On a tall plate, a square box has more percent of width than of height. Like "Crop: 35 35 36 25".
> 5. If you aren't sure it is the right bird, save nothing and ask me.
