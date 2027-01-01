# Bird drawings

For the AI setting this up. Your human only has to say "find a drawing for each new bird", once or every day.

The module hears birds and saves the list. The screens (`screen/`, `recent/`, `clock/`, `day/`) show a drawing for each, from a notes board of your human's, through a board key named `bird_pictures`. A bird without one shows its name alone.

The board, "Bird Pictures", has one note per bird: the title is the bird's common name, the drawing is attached, and one line says `Scientific name: Cardinalis cardinalis`. A line `Crop: 10 32 60 45` (left, top, width and height in percent) shows only that part of the picture.

## Where the drawings come from

John James Audubon's *The Birds of America* (1827 to 1838) is in the public domain. Use the National Gallery of Art's images of it: the Gallery [releases them under CC0](https://www.nga.gov/open-access-images.html), free for any use. Don't take files from audubon.org or a university's site: their terms can be narrower.

- [`pictures/pictures.json`](pictures/pictures.json): 15 common birds, already cut. `image` is the address to attach.
- [`pictures/audubon-plates.json`](pictures/audubon-plates.json): 434 of the book's 435 plates, each with its number, Audubon's title and the start of its image address.

An address is `<image>/<part>/!1200,1200/0/default.jpg`. The part is `full`, or `pct:left,top,width,height` in percent of the plate.

## For each bird without a drawing

1. Compare the Birds board with Bird Pictures, by scientific name. Do the rest for each bird that was heard and has no note.
2. If it is in `pictures.json`, use that address and go to step 5.
3. Find it in `audubon-plates.json`. Audubon's names are often old ones, and some plates hold several species under one title. Look at the plate (`full`) and check that it shows this species.
4. Choose the part to show: a box about as wide as it is tall in pixels, with some room around the bird, and no caption. On a tall plate that box has more percent of width than of height. Keep several birds of the species if they fit, otherwise the male. Look at the cut before you save it.
5. Add a note to Bird Pictures: the title, the "Scientific name:" line, then "John James Audubon, The Birds of America, plate N. Courtesy National Gallery of Art, Washington. CC0." Attach the picture from its address.
6. If Audubon didn't draw it, look for another drawing whose own page, at the museum or library that holds it, says public domain or CC0 with no limit on use. No photos. Show your human the one you found before you save it.
7. If you aren't sure it is the right bird, save nothing and ask.
