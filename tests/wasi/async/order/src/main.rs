//! The program of the async composition: several calls of the library at once.
wit_bindgen::generate!({ path: "../wit", world: "order-w" });

use demo::shop::shelf::{Book, count, find, titles};
use futures::future::{join, join3, join_all};

fn main() {
    wit_bindgen::block_on(async {
        let books = [Book::new("Dune", 60), Book::new("Emma", 20), Book::new("Ulysses", 40)];
        // all read at once: the shortest is done first
        let done = std::cell::RefCell::new(Vec::new());
        let read = async |b: &Book| {
            let n = b.read().await;
            done.borrow_mut().push(b.title());
            n
        };
        let r = join3(read(&books[0]), read(&books[1]), read(&books[2])).await;
        println!("read {r:?}: {}", done.borrow().join(", "));
        // the text goes while the library counts it
        let (mut tx, rx) = wit_stream::new();
        let text: String = (0..200).map(|i| format!("word{} ", i * i)).collect();
        let bytes = text.len();
        let (tally, left) = join(count(rx), async move {
            let mut left = 0;
            for part in text.as_bytes().chunks(300) {
                left += tx.write_all(part.to_vec()).await.len();
            }
            left
        }).await;
        println!("counted {} words, {} bytes of {bytes}, longest {}, {left} left", tally.words, tally.bytes, tally.longest);
        // strings that come one at a time, from a task that goes on after its return
        let mut s = titles(books.iter().collect()).await;
        while let Some(t) = s.next().await {
            println!("title {t}");
        }
        let found = join_all([("Emma", 9), ("", 3), ("Dracula", 1)].map(|(t, d)| find(t.into(), d))).await;
        for f in found {
            match f {
                Ok(b) => println!("found {}, {} to read", b.title(), b.read().await),
                Err(e) => println!("error: {e}"),
            }
        }
    });
}
